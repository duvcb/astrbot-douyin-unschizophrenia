"""抖音桥：推荐流抓取、私信读写、点赞与原生转发。

设计原则：
- 全部用代码操作 DOM（选择器），不把界面截图丢给模型 → 操作层零 token
- 有头浏览器 + 持久化 profile（无头会被识别成验证码）
- 每个动作都有等待与回退，失败抛异常由上层决定

CLI（用于手动验证）：
  python bridge.py feed 6
  python bridge.py dm-list
  python bridge.py dm-read "天才小白猫"
  python bridge.py dm-send "天才小白猫" "在吗"
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime

# 本地补丁(bridgebundle_20261203)：工作目录从环境变量 BRIDGE_WORKDIR 读，
# 默认落到插件目录旁的 bridge_workdir/。profile（登录态）、out（截图）跟着走，
# 不再写死 E 盘；同一环境变量也控制 service.py 的日志和锁清理，保证指向一致。
_BASE = os.environ.get("BRIDGE_WORKDIR") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bridge_workdir"
)
try:
    os.makedirs(_BASE, exist_ok=True)
    os.makedirs(os.path.join(_BASE, "out"), exist_ok=True)
    os.makedirs(os.path.join(_BASE, "logs"), exist_ok=True)
except Exception:
    pass
PROFILE = os.path.join(_BASE, "profile")
OUT = os.path.join(_BASE, "out")

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from playwright.sync_api import Page, sync_playwright

HOME = "https://www.douyin.com/?recommend=1&from_nav=1"
MSG_ENTRY = '[data-e2e="im-entry"]'
DM_PANEL = '[data-e2e="im-dialog"]'
CONV_ITEM = '[data-e2e="conversation-item"]'


def log(*a):
    line = datetime.now().strftime("[%H:%M:%S]") + " " + " ".join(str(x) for x in a)
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        with open(os.path.join(_BASE, "logs", "bridge_debug.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _busy_guard(fn):
    """页面操作期间支起「忙」标记，让私信轮询别来动页面。

    私信轮询每 2~3 秒一次，一旦发现页面上的监听标记没了就会重装，
    而重装的第一步是打开私信面板——正好盖在作品页上，把点击位置挤歪。
    """

    def wrapper(self, *a, **kw):
        self._busy = int(getattr(self, "_busy", 0)) + 1
        try:
            return fn(self, *a, **kw)
        finally:
            self._busy = max(0, int(getattr(self, "_busy", 1)) - 1)

    try:
        wrapper.__name__ = fn.__name__
        wrapper.__doc__ = fn.__doc__
    except Exception:
        pass
    return wrapper


class DouyinBridge:
    def __init__(self, headless: bool = False):
        self.headless = headless
        self._pw = None
        self.ctx = None
        self.page: Page | None = None
        self._cards: dict[str, dict] = {}

    # ---------- 生命周期 ----------

    def start(self):
        os.makedirs(OUT, exist_ok=True)
        self._pw = sync_playwright().start()
        self.ctx = self._pw.chromium.launch_persistent_context(
            PROFILE,
            headless=self.headless,
            viewport={"width": 1280, "height": 900},
            args=["--disable-blink-features=AutomationControlled",
                  "--window-position=2000,2000"]
                 # 本地补丁(startmin_20261219)：后台启动时直接最小化，不弹到屏幕上。
                 + (["--start-minimized"] if sys.platform == "win32" and not self.headless else []),
            locale="zh-CN",
        )
        self.ctx.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        return self

    def stop(self):
        try:
            if self.ctx:
                self.ctx.close()
        finally:
            if self._pw:
                self._pw.stop()

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()

    def logged_in(self) -> bool:
        return any(c.get("name") in ("sessionid", "sessionid_ss") and c.get("value")
                   for c in self.ctx.cookies())

    # ---------- 基础 ----------

    def goto_home(self, wait: int = 7000):
        try:
            import inspect as _inspect
            _caller = _inspect.stack()[1].function
        except Exception:
            _caller = "?"
        self._log("nav: goto_home 开始（页面会整页重开）调用方=%s" % _caller)
        self.page.goto(HOME, wait_until="domcontentloaded", timeout=60000)
        self.page.wait_for_timeout(wait)
        self._log("nav: goto_home 完成 url=%s" % ((self.page.url or "")[:70],))

    def screenshot(self, name: str):
        path = os.path.join(OUT, name)
        try:
            self.page.screenshot(path=path)
        except Exception as e:
            log("截图失败:", e)
        return path

    # ---------- 扫码登录（复用桥自己的窗口） ----------

    def _show_window(self) -> None:
        """把桥自己的 Chromium 窗口从屏幕外/最小化恢复并移到屏幕内。

        本地补丁(login_own_window_20261229)：只操作桥现有的窗口，不新开浏览器/
        profile。每一步失败只记日志不抛，保证即使 CDP 不可用也至少试过
        bring_to_front。
        """
        try:
            self.page.bring_to_front()
        except Exception as e:
            log("显示窗口: bring_to_front 失败:", e)
        cdp = None
        try:
            cdp = self.ctx.new_cdp_session(self.page)
            win = cdp.send("Browser.getWindowForTarget")
            cdp.send(
                "Browser.setWindowBounds",
                {
                    "windowId": win["windowId"],
                    "bounds": {
                        "left": 120,
                        "top": 80,
                        "width": 1280,
                        "height": 900,
                        "windowState": "normal",
                    },
                },
            )
            # 只读回查一下，写进 steps.log 方便排查窗口到底恢复没有
            try:
                bounds = cdp.send(
                    "Browser.getWindowBounds", {"windowId": win["windowId"]}
                ).get("bounds", {})
                self._log(
                    "login: 窗口已恢复 id=%s state=%s left=%s top=%s size=%sx%s"
                    % (
                        win["windowId"],
                        bounds.get("windowState"),
                        bounds.get("left"),
                        bounds.get("top"),
                        bounds.get("width"),
                        bounds.get("height"),
                    )
                )
            except Exception as e:
                log("显示窗口: 回查窗口位置失败:", e)
        except Exception as e:
            log("显示窗口: CDP 恢复窗口失败:", e)
        finally:
            if cdp is not None:
                try:
                    cdp.detach()
                except Exception as e:
                    log("显示窗口: detach CDP 失败:", e)

    @_busy_guard
    def begin_login(self, wait: int = 600) -> dict:
        """让后台桥自己的窗口显示抖音登录页（不新开浏览器）。

        本地补丁(login_own_window_20261229)：以前这里另起 login.py 抢同一份
        profile 的锁；现在直接复用桥的窗口和 ctx。立即返回、不阻塞等扫码；
        登录态由桥自己的 self.ctx.cookies() 实时读取，service.py 的 /health
        负责把结果记到 status.json。wait 仅记日志/兼容接口。
        """
        self._log("login: begin_login 开始 wait=%s" % (wait,))
        if self.logged_in():
            self._log("login: 已有登录态，不导航")
            return {"ok": True, "already": True, "reason": "already_logged_in"}
        if self.headless:
            self._log("login: 无窗口模式，拒绝显示登录窗口")
            return {
                "ok": False,
                "reason": "headless",
                "error": "桥当前是无窗口模式，无法显示扫码窗口",
            }
        page = self.page
        if page is None or page.is_closed():
            self._log("login: 桥的页面不在了，尝试重开")
            try:
                alive = bool(self.ensure_alive())
            except Exception as e:
                alive = False
                log("重新打开浏览器出错:", e)
            page = self.page
            if not alive or page is None or page.is_closed():
                self._log("login: 浏览器不可用，放弃显示登录窗口")
                return {
                    "ok": False,
                    "reason": "browser_dead",
                    "error": "桥的浏览器没能重新打开，无法显示扫码窗口",
                }
        self._show_window()
        try:
            page.goto(
                "https://www.douyin.com/",
                wait_until="domcontentloaded",
                timeout=60000,
            )
        except Exception as e:
            log("打开登录页出错:", e)
            self._log("login: 打开登录页出错 err=%s" % (str(e)[:120],))
            return {
                "ok": True,
                "already": False,
                "warning": "打开登录页出错，窗口已显示，可在窗口里刷新/点登录",
                "error": str(e)[:200],
            }
        url = (page.url or "")[:120]
        self._log("login: 已打开登录页 url=%s" % (url,))
        return {"ok": True, "already": False, "url": url}

    # ---------- 推荐流 ----------

    CARD_JS = r"""() => {
        const cands = [];
        document.querySelectorAll('div').forEach(el => {
            const t = (el.innerText || '').trim();
            if (t.length < 15 || t.length > 400) return;
            if (!el.querySelector('img')) return;
            if (!/·|\d{2}:\d{2}|万|@/.test(t)) return;
            const inner = Array.from(el.querySelectorAll('div')).some(c => {
                const ct = (c.innerText || '').trim();
                return ct.length > 15 && ct.length < 400 && c.querySelector('img')
                       && /·|\d{2}:\d{2}|万|@/.test(ct);
            });
            if (inner) return;
            const img = el.querySelector('img');
            cands.push({
                text: t.slice(0, 400),
                cover: img ? (img.src || '') : '',
                cls: (el.className || '').toString().split(' ')[0]
            });
        });
        return cands;
    }"""

    def _is_busy(self) -> bool:
        """只有正在操作页面时才算忙（刷视频/转发/读评论）。

        这里原来还留了 60 秒静默窗口，结果转发结束后她想补的那句感想
        发不出去（面板打不开、/dm/send 直接 400）。改成操作一结束立刻放开。
        """
        # 本地补丁(tasklease_20270101)：整轮占用牌或临时忙计数任一为真都算忙。
        return int(getattr(self, "_busy", 0)) > 0 or getattr(self, "_task_lease", None) is not None

    def _log(self, msg: str) -> None:
        """刷视频每一步都留一行，写进 steps.log，出岔子时按时间翻就能知道卡在哪。"""
        line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
        try:
            with open(os.path.join(_BASE, "logs", "steps.log"), "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
        try:
            print(line, flush=True)
        except Exception:
            pass

    def _settle_dm(self, name: str = "") -> None:
        """开作品页后主动把私信监听装一遍（面板保持开着），再回去点分享。

        页面一跳转，window.__dy_watch_installed 就没了；插件下一次轮询
        （2~3 秒一次）会重装监听，而重装第一步就是把面板弹出来——正好
        盖在作品页上，把点击位置挤歪。这里先把它装好并等面板稳定（面板
        本来就该开着），后面整个转发过程插件就不会再去重装。
        """
        target = (name or "").strip() or os.environ.get("BRIDGE_PEER", "")
        prev = getattr(self, "_force_dm", False)
        self._force_dm = True
        try:
            ok = self.dm_watch_install(target)
            self._log("share: 预装私信监听 name=%s ok=%s" % (target, ok))
        except Exception as e:
            self._log("share: 预装私信监听失败 %s" % e)
        finally:
            self._force_dm = prev
        # 面板本来就该开着（页面内监听靠它扫消息），所以不关它。
        # 这里只做一件事：等它开完、布局稳定下来，免得它正好在点击过程中
        # 才展开，把右侧操作栏的位置挤歪。
        for _ in range(10):
            try:
                if self._panel_open():
                    break
            except Exception:
                pass
            self.page.wait_for_timeout(500)
        try:
            opened = self._panel_open()
        except Exception:
            opened = False
        self._log("share: 私信面板开=%s，等它稳定再转发" % opened)
        self.page.wait_for_timeout(800)

    def _open_video_page(self, mid: str, require_bar: bool = False) -> bool:
        """直接打开作品页，等到动作栏真的渲染出来再返回。

        require_bar=True 时，等不到动作栏就抛错（转发场景：宁可放弃也不空点）。
        """
        url = "https://www.douyin.com/video/%s" % mid
        if mid and mid in (self.page.url or ""):
            self._log("share: 已经在作品页，不重复导航 mid=%s" % mid)
        else:
            self.page.goto(url, wait_until="domcontentloaded", timeout=60000)
            self.page.wait_for_timeout(2500)
        if mid not in (self.page.url or ""):
            raise RuntimeError("作品页没打开（当前地址 %s），不转别的" % ((self.page.url or "")[:60],))
        # 不再用 window.scrollTo 回顶：作品页的滚动在内部容器里，这句是空操作。
        # 需要滚到位的地方交给 hover() 的 scrollIntoViewIfNeeded。
        # 动作栏要"存在 + 有尺寸 + 位置连续两次一致"，否则就是还没渲染完
        ok = self._wait_action_bar(timeout_s=15)
        self._log("share: 作品页就绪 mid=%s ok=%s" % (mid, ok))
        if require_bar and not ok:
            raise RuntimeError("作品页操作栏没渲染出来（等了约 15 秒），不空点")
        return ok

    def _wait_action_bar(self, timeout_s: float = 15) -> bool:
        """等到分享图标/动作栏有尺寸且位置连续两次一致。"""
        js = r"""() => {
            const el = document.querySelector('[data-e2e="video-share-icon-container"]')
                || document.querySelector('[data-e2e="video-player-share"]')
                || document.querySelector('[data-e2e="video-detail"]');
            if (!el) return null;
            const r = el.getBoundingClientRect();
            return {x: Math.round(r.x), y: Math.round(r.y),
                    w: Math.round(r.width), h: Math.round(r.height)};
        }"""
        import time as _t

        deadline = _t.time() + float(timeout_s or 15)
        prev = None
        while _t.time() < deadline:
            try:
                cur = self.page.evaluate(js)
            except Exception:
                cur = None
            if cur and cur.get("w", 0) > 2 and cur.get("h", 0) > 2:
                if prev and prev == cur:
                    return True
                prev = cur
            else:
                prev = None
            self.page.wait_for_timeout(300)
        return False

    def _dump_share_panel(self, tag: str) -> None:
        """分享失败时把面板真实结构打进 steps.log（只读页面，不改任何行为）。"""
        try:
            data = self.page.evaluate(r"""() => {
                const out = {url: location.href, e2e: [], rows: [], panel: false, text: ''};
                let panel = null;
                for (const el of Array.from(document.querySelectorAll('div'))) {
                    const t = (el.innerText || '').trim();
                    if (!t || t.length > 400) continue;
                    if (!t.startsWith('分享')) continue;
                    const r = el.getBoundingClientRect();
                    if (r.width > 300 && r.height > 200) { panel = el; break; }
                }
                const root = panel || document.body;
                const seen = new Set();
                root.querySelectorAll('[data-e2e]').forEach(el => {
                    const v = el.getAttribute('data-e2e');
                    if (v) seen.add(v);
                });
                out.e2e = Array.from(seen).slice(0, 60);
                root.querySelectorAll('div').forEach(el => {
                    const t = (el.innerText || '').trim();
                    if (!t || t.length > 60) return;
                    const r = el.getBoundingClientRect();
                    if (r.width < 120 || r.width > 500) return;
                    if (r.height < 20 || r.height > 120) return;
                    out.rows.push({t: t.replace(/\n/g, ' | '), x: Math.round(r.x), y: Math.round(r.y),
                                   w: Math.round(r.width), h: Math.round(r.height)});
                });
                out.rows = out.rows.slice(0, 40);
                out.panel = !!panel;
                out.text = (panel ? panel.innerText : document.body.innerText).replace(/\n+/g, ' | ').slice(0, 700);
                return out;
            }""")
            self._log("share: DUMP[%s] panel=%s url=%s" % (tag, data.get("panel"), (data.get("url") or "")[:80]))
            self._log("share: DUMP[%s] e2e=%s" % (tag, ",".join(data.get("e2e") or [])[:400]))
            self._log("share: DUMP[%s] text=%s" % (tag, data.get("text") or ""))
            for r in (data.get("rows") or []):
                self._log("share: DUMP[%s] row %r @(%s,%s) %sx%s" % (
                    tag, r.get("t"), r.get("x"), r.get("y"), r.get("w"), r.get("h")))
        except Exception as e:
            self._log("share: DUMP[%s] 失败 %s" % (tag, e))

    def _open_share_panel(self) -> bool:
        """按优先级逐个试分享图标，唯一且可见才点；面板出现才算成功。"""
        sels = ['[data-e2e="feed-active-video"] [data-e2e="video-player-share"]',
                '[data-e2e="video-detail"] [data-e2e="video-player-share"]',
                '[data-e2e="video-player-share"]',
                '[data-e2e="video-share-icon-container"]',
                '[data-e2e="share-icon"]']
        for attempt in range(3):
            for sel in sels:
                try:
                    loc = self.page.locator(sel)
                    n = loc.count()
                except Exception as e:
                    self._log("share: 查 %s 出错 %s" % (sel, e))
                    continue
                if n != 1:
                    self._log("share: %s 匹配到 %d 个，跳过" % (sel, n))
                    continue
                try:
                    # 不可见就等，最多 1 秒；等不到就跳过。
                    # 看不见的图标绝不点——点了也是空点，还会把坐标赌到别的东西上。
                    # 只等 1 秒是因为实测：详情页上那两个 video-player-share 选择器
                    # 永远不可见（40 次等待、0 次成功），它们不是"还没渲染"，
                    # 而是根本不可见，等再久也不会有变化。
                    visible = False
                    for _ in range(2):
                        try:
                            if loc.first.is_visible():
                                visible = True
                                break
                        except Exception:
                            pass
                        self.page.wait_for_timeout(500)
                    if not visible:
                        self._log("share: %s 等了 1 秒仍不可见，跳过" % sel)
                        continue
                    # 别点到作者头像/名字上——那是个 /user/ 链接，点开就弹作者主页
                    link = loc.first.evaluate(r"""el => {
                        const a = el.closest('a');
                        return a ? (a.getAttribute('href') || '') : '';
                    }""")
                    if "/user/" in (link or ""):
                        self._log("share: %s 这条命中作者链接，跳过" % sel)
                        continue
                    # 先 hover：Playwright 会自己把元素滚进视口（这就是那一下上滚）。
                    # 滚完之后再等页面静止，最后才点——顺序反了会点在自己刚引起的滚动上。
                    try:
                        loc.first.hover()
                    except Exception as e:
                        self._log("share: %s hover 失败 %s" % (sel, e))
                        continue
                    self.page.wait_for_timeout(300)
                    if not self._settle_before_click(loc.first, buffer_ms=1000):
                        self._log("share: %s 位置还没稳定，先不点" % sel)
                        continue
                    if not self._click_icon_safely(loc.first):
                        self._log("share: %s 落点会点到作者，跳过" % sel)
                        continue
                    self._log("share: 点了分享图标（%s）" % sel)
                except Exception as e:
                    self._log("share: 点 %s 出错 %s" % (sel, e))
                    continue
                for _ in range(12):
                    try:
                        if self.page.evaluate("() => document.body.innerText.includes('分享给朋友')"):
                            self._log("share: 分享面板已开（第 %d 次尝试）" % (attempt + 1))
                            return True
                    except Exception:
                        pass
                    self.page.wait_for_timeout(500)
        return False

    CUR_JS = r"""() => {
        const els = [...document.querySelectorAll('[data-e2e="feed-active-video"]')];
        for (const el of els) {
            const r = el.getBoundingClientRect();
            if (r.bottom < innerHeight * 0.25 || r.top > innerHeight * 0.75) continue;
            const player = el.querySelector('[data-e2e="player-container"]') || el;
            const cls = (el.className || '') + ' ' + (player.className || '');
            let id = (/video_(\d+)/.exec(cls) || [])[1] || '';
            if (!id) {
                const a = el.querySelector('a[href*="/video/"]');
                if (a) id = (/\/video\/(\d+)/.exec(a.getAttribute('href') || '') || [])[1] || '';
            }
            if (id) return id;
        }
        return '';
    }"""

    def _seek_in_feed(self, mid: str, rolls: int = 12) -> bool:
        """按「一条一条」的方式在推荐流里找目标：用上下键切，不用滚轮。

        滚轮一次会跨好几条，整屏直接换掉，所以永远对不上；
        上下键才是老老实实切下一条/上一条。
        """
        def cur_id():
            try:
                return self.page.evaluate(self.CUR_JS) or ""
            except Exception:
                return ""

        if cur_id() == mid:
            self._log("share: 目标就是当前屏 mid=%s" % mid)
            return True

        for key in ("ArrowUp", "ArrowDown"):
            for i in range(rolls):
                try:
                    self.page.keyboard.press(key)
                except Exception:
                    break
                self.page.wait_for_timeout(900)
                if cur_id() == mid:
                    self._log("share: 按 %s 切了 %d 条找到 mid=%s" % (key, i + 1, mid))
                    return True
                if cur_id() == "":
                    break

        self._log("share: 上下切了 %d 条也没这条 mid=%s" % (rolls * 2, mid))
        return False

    def reload_home(self) -> str:
        """把页面刷回首页顶部，让下一次抓卡片从干净的位置开始。"""
        self._log("nav: reload_home 被调用（整页重开）")
        self.goto_home()
        try:
            self.page.reload(wait_until="domcontentloaded", timeout=60000)
        except Exception:
            pass
        self.page.wait_for_timeout(1500)
        return self.page.url

    @_busy_guard
    def feed(self, limit: int = 10, scrolls: int = 12) -> list[dict]:
        """读推荐流：一屏一条视频，读当前播放器，读一条滑一条。"""
        # 判断该不该重开页面：必须是推荐流容器在，且地址不在作品详情页。
        # 只看「有没有 video」会被作品页骗过去——评论转发/转发之后页面就停在那儿，
        # 下一次自主刷刷到的就是空的，标题初筛必然一条都挑不出来。
        try:
            url = self.page.url or ""
            has_feed = bool(self.page.evaluate(
                "() => !!document.querySelector('[data-e2e=\"feed-active-video\"]')"))
        except Exception:
            url, has_feed = "", False
        on_detail = ("/video/" in url) or ("modal_id=" in url)
        if has_feed and not on_detail:
            self._log("feed: 已经在推荐流，不重开")
        else:
            self._log("feed: 当前不在推荐流（%s），重开首页" % (url or "?")[-30:])
            self.goto_home()
        seen: dict[str, dict] = {}
        rolls = 0

        for _ in range(max(1, scrolls)):
            cards = self.page.evaluate(self.CARD_JS_LIKE)
            for c in cards:
                key = c.get("modal_id") or c.get("title", "")[:60]
                if key and key not in seen:
                    seen[key] = c
            if len(seen) >= limit:
                break
            # 诊断：看清切换到底有没有发生
            try:
                diag = self.page.evaluate(r"""() => {
                    const els = [...document.querySelectorAll('[data-e2e="feed-active-video"]')];
                    const vis = els.filter(e => { const r = e.getBoundingClientRect();
                        return r.height > 80 && r.bottom > 0 && r.top < innerHeight; });
                    const vids = [...document.querySelectorAll('video')].map(v => (v.src || '').slice(-12));
                    return { total: els.length, visible: vis.length, videos: vids.slice(0, 3) };
                }""")
                self._log("feed诊断: url=%s 容器%d 可见%d 视频%s" % (
                    (self.page.url or "")[-24:], diag.get("total"), diag.get("visible"), diag.get("videos")))
            except Exception as e:
                self._log("feed诊断失败: %s" % e)
            # 切下一条：焦点要落在画面上，但绝不能按坐标乱点——
            # 上次就点到作者名上，浏览器直接开了作者主页。这里只点 video 元素本身。
            try:
                v = self.page.locator("video").first
                if v.count():
                    v.click(position={"x": 40, "y": 40}, timeout=3000, force=True)
                    self.page.wait_for_timeout(300)
            except Exception as e:
                self._log("feed: 点视频拿焦点失败 %s" % e)
            try:
                self.page.keyboard.press("ArrowDown")
            except Exception:
                try:
                    self.page.evaluate("window.scrollBy(0, 700)")
                except Exception:
                    pass
            rolls += 1
            self.page.wait_for_timeout(1400)
        self._log("feed: 滚了 %d 次，拿到 %d 条（要 %d 条）" % (rolls, len(seen), limit))

        result = []
        for c in seen.values():
            if len(result) >= limit:
                break
            result.append({
                "title": c["title"],
                "likes": c["count"],
                "liked": False,
                "modal_id": c.get("modal_id") or "",
            })
        # 记住这次抓取时的位置，like() 可以直接点，不用重新加载页面
        self._cards = {c["title"]: c for c in seen.values()}

        # 链接里读不到 id 的，才点标题 → 读 URL → Esc 补一次
        from_link = sum(1 for it in result if it.get("modal_id"))
        # 不做「点开读地址栏补 id」：点开会把页面切走、推荐流重排，
        # 反而让刚挑的那条再也对不上。读不到 id 的条目就跳过。
        got = from_link
        self._log("feed: %d/%d 条有 id（都来自 href/播放器，缺的直接跳过）" % (got, len(result)))
        return result

    CARD_JS_LIKE = r"""() => {
        const out = [];
        const visible = el => { const r = el.getBoundingClientRect();
            return r.width > 80 && r.height > 80 && r.bottom > 0 && r.top < innerHeight; };
        const workId = href => { try { const u = new URL(href, location.href);
            return (/\/video\/(\d+)/.exec(u.pathname) || [])[1] || u.searchParams.get('modal_id')
                || u.searchParams.get('aweme_id') || ''; } catch { return ''; } };

        // 推荐流是「一屏一条」：读当前播放器，不解析瀑布流卡片
        let roots = [...document.querySelectorAll('[data-e2e="feed-active-video"]')].filter(visible);
        if (!roots.length) {
            roots = [...document.querySelectorAll('video')].filter(visible).map(v =>
                v.closest('[data-e2e="feed-active-video"],[data-e2e="video-detail"],[data-e2e="player-container"]') || v)
                .filter(Boolean);
        }

        for (const el of roots) {
            const playerEl = el.querySelector('[data-e2e="player-container"]') || el;
            const cls = (el.className || '') + ' ' + (playerEl.className || '');
            let vid = (/video_(\d+)/.exec(cls) || [])[1] || '';
            if (!vid) {
                const a = el.closest('a[href*="/video/"]') || el.querySelector('a[href*="/video/"]');
                if (a) vid = workId(a.getAttribute('href') || '');
            }
            if (!vid) vid = workId(location.href);

            const descEl = el.querySelector('[data-e2e="video-desc"],[data-e2e="video-title"],[class*="video-info-detail"]');
            let title = ((descEl && descEl.innerText) || '').trim();
            if (!title) title = (el.innerText || '').trim();

            const authorEl = [...el.querySelectorAll('span,div')].find(e =>
                e.childElementCount === 0 && /^@/.test((e.textContent || '').trim()));
            const r = el.getBoundingClientRect();

            out.push({ title: title.slice(0, 60),
                       author: ((authorEl && authorEl.textContent) || '').trim(),
                       modal_id: vid, count: '',
                       lx: r.left, ly: r.top, lw: r.width, lh: r.height,
                       tx: r.left + r.width / 2, ty: r.top + r.height / 2 });
        }

        const seen = new Set();
        return out.filter(x => x.modal_id && !seen.has(x.modal_id) && seen.add(x.modal_id));
    }"""

    def like(self, title: str = "", index: int = 0, modal_id: str = "") -> dict:
        """点赞：对着当前这条按 z（抖音网页端的快捷键），不点坐标。"""
        if modal_id:
            try:
                cur = self.page.evaluate(self.CUR_JS)
            except Exception:
                cur = ""
            if cur != modal_id and not self._seek_in_feed(modal_id):
                raise RuntimeError("推荐流里没找到这条（id=%s），不点赞" % modal_id)
        self._log("like: 按 z 点赞（%s）" % (modal_id or title or "当前这条"))
        self.page.keyboard.press("z")
        self.page.wait_for_timeout(1200)
        return {"ok": True, "title": title, "liked": True, "by": "keyboard-z"}

    def resolve_link(self, url: str) -> dict:
        """把 v.douyin.com 短链解析成作品 ID。"""
        import re as _re

        try:
            r = self.ctx.request.get(url, max_redirects=8, timeout=60000)
            final = r.url or ""
            m = (_re.search(r"/(?:video|note|slides)/(\d+)", final)
                 or _re.search(r"modal_id=(\d+)", final)
                 or _re.search(r"/(\d{15,})", final))
            log("链接解析:", url[:40], "->", final[:80])
            return {"url": final, "modal_id": m.group(1) if m else ""}
        except Exception as e:
            log("链接解析失败:", e)
            return {"url": "", "modal_id": ""}
    def page_dump(self, sel: str = "") -> dict:
        """调试端点：dump 当前页面的图与容器结构（notefixg_20261204）。

        返回：og meta 列表、全部 data-e2e 计数、qualifying img（尺寸+最近
        3 层祖先）、可选 sel 命中的元素数量。只读，不导航不点击。
        """
        try:
            return self.page.evaluate(
                r"""(sel) => {
                    const og = [];
                    document.querySelectorAll('meta[property^="og:"]').forEach(m => {
                        og.push(m.getAttribute('property') + ' = ' + (m.content || '').slice(0, 100));
                    });
                    const e2e = {};
                    document.querySelectorAll('[data-e2e]').forEach(el => {
                        const k = el.getAttribute('data-e2e');
                        e2e[k] = (e2e[k] || 0) + 1;
                    });
                    const anc3 = (el) => {
                        const out = [];
                        let p = el.parentElement;
                        for (let i = 0; i < 3 && p; i++, p = p.parentElement) {
                            let tag = p.tagName;
                            const e2 = p.getAttribute('data-e2e');
                            if (e2) tag += '[data-e2e=' + e2 + ']';
                            let cls = (typeof p.className === 'string' ? p.className : '').trim();
                            if (cls) tag += ' cls:' + cls.split(/\s+/).slice(0, 3).join(' ');
                            out.push(tag.slice(0, 120));
                        }
                        return out;
                    };
                    const imgs = [];
                    document.querySelectorAll('img').forEach(im => {
                        const s = im.currentSrc || im.src || '';
                        if (!/^https?:/.test(s)) return;
                        const r = im.getBoundingClientRect();
                        if (r.width < 80) return;
                        imgs.push({src: s.slice(0, 110), w: Math.round(r.width), h: Math.round(r.height), anc: anc3(im)});
                    });
                    let selCount = 0;
                    try { selCount = document.querySelectorAll(sel).length; } catch (e) { selCount = -1; }
                    // 描述元素分布（notefixi_20261204）：视频/图文文案可能挂在多层
                    // swiper 结构里，需要每条的文本、位置、是否在浮页容器内才能选中。
                    const inModal = (el) => {
                        const m = document.querySelector('[data-e2e="modal-video-container"]');
                        return !!(m && m.contains(el));
                    };
                    const descs = [];
                    document.querySelectorAll(
                        '[data-e2e="video-desc"], [data-e2e="detail-video-desc"], [class*="video-info-detail"]'
                    ).forEach(el => {
                        const r = el.getBoundingClientRect();
                        const anc = [];
                        let p = el.parentElement;
                        for (let i = 0; i < 3 && p; i++, p = p.parentElement) {
                            let tag = p.tagName;
                            const e2 = p.getAttribute('data-e2e');
                            if (e2) tag += '[data-e2e=' + e2 + ']';
                            let cls = (typeof p.className === 'string' ? p.className : '').trim();
                            if (cls) tag += ' cls:' + cls.split(/\s+/).slice(0, 3).join(' ');
                            anc.push(tag.slice(0, 110));
                        }
                        descs.push({
                            text: (el.innerText || '').slice(0, 90).replace(/\n/g, ' | '),
                            x: Math.round(r.x), y: Math.round(r.y),
                            w: Math.round(r.width), h: Math.round(r.height),
                            modal: inModal(el), anc: anc,
                        });
                    });
                    return {url: (location.href || '').slice(0, 120), og: og, data_e2e: e2e,
                            imgs: imgs.slice(0, 40), sel_count: selCount, descs: descs};
                }""",
                sel or "")
        except Exception as e:
            return {"error": str(e)}

    def dom_probe(self, sel: str = '[class*="comment-input"]') -> dict:
        """只读探针(domprobe_20261231)：把命中元素的祖先链、是否被盖住、是否在浮层里都记下来。不点击、不导航。"""
        try:
            return self.page.evaluate(r"""(sel) => {
                const rect = (e) => { const r = e.getBoundingClientRect(); return {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height), visible: r.width > 0 && r.height > 0}; };
                const chain = (e) => {
                    const out = [];
                    let p = e;
                    for (let i = 0; i < 14 && p; i++, p = p.parentElement) {
                        const e2 = (p.getAttribute && p.getAttribute('data-e2e')) || '';
                        const id = p.id || '';
                        const c = (typeof p.className === 'string' ? p.className : '').trim();
                        const r = p.getBoundingClientRect();
                        out.push({tag: p.tagName, e2e: e2, id: id, cls: c.slice(0, 120), x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height)});
                    }
                    return out;
                };
                const covered = (e) => {
                    const r = e.getBoundingClientRect();
                    if (!(r.width > 0 && r.height > 0)) return null;
                    try {
                        const t = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
                        return !!(t && (t === e || e.contains(t) || t.contains(e)));
                    } catch (err) { return null; }
                };
                const inModal = (e) => {
                    const m = document.querySelector('[data-e2e="modal-video-container"]');
                    return !!(m && m.contains(e));
                };
                const els = [...document.querySelectorAll(sel)];
                const out = els.map(e => {
                    const cs = getComputedStyle(e);
                    return Object.assign({cls: (typeof e.className === 'string' ? e.className : '').slice(0, 160), text: (e.innerText || '').slice(0, 300), covered: covered(e), inModal: inModal(e), display: cs.display, visibility: cs.visibility, opacity: cs.opacity, zIndex: cs.zIndex, chain: chain(e)}, rect(e));
                });
                return {ok: true, url: location.href, sel: sel, count: els.length, items: out};
            }""", sel)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def ui_probe(self, action: str = "snapshot") -> dict:
        """页面分层探针(ui_probe_20270101)：只读取各层评论框/浮层/图标；click_feed_comment 只点首页评论图标，不打字、不发布。"""
        js = r"""() => {
            const cls = (e) => (typeof e.className === 'string' ? e.className : '').trim();
            const e2e = (e) => (e.getAttribute && e.getAttribute('data-e2e')) || '';
            const rect = (e) => {
                const r = e.getBoundingClientRect();
                return {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height),
                        right: Math.round(r.right), bottom: Math.round(r.bottom)};
            };
            const style = (e) => {
                const cs = getComputedStyle(e);
                return {display: cs.display, visibility: cs.visibility, opacity: cs.opacity,
                        pointerEvents: cs.pointerEvents, zIndex: cs.zIndex, position: cs.position};
            };
            const chain = (e, n) => {
                const out = [];
                let p = e;
                for (let i = 0; i < n && p; i++, p = p.parentElement) {
                    out.push({tag: p.tagName, id: p.id || '', e2e: e2e(p), cls: cls(p).slice(0, 120), rect: rect(p)});
                }
                return out;
            };
            const hit = (e) => {
                const r = e.getBoundingClientRect();
                if (!(r.width > 0 && r.height > 0)) return null;
                let t = null;
                try { t = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2); } catch (err) { return {error: String(err)}; }
                if (!t) return null;
                return {tag: t.tagName, id: t.id || '', e2e: e2e(t), cls: cls(t).slice(0, 120),
                        text: (t.innerText || '').slice(0, 120), rect: rect(t),
                        isSelfOrInsideTarget: !!(t === e || e.contains(t)),
                        isAncestorOfTarget: !!(t !== e && t.contains(e)), chain: chain(t, 6)};
            };
            const modal = document.querySelector('[data-e2e="modal-video-container"]');
            const inputs = [...document.querySelectorAll('[class*="comment-input"]')].map((e, idx) => {
                const r = e.getBoundingClientRect();
                return {idx: idx, tag: e.tagName, id: e.id || '', cls: cls(e).slice(0, 160), text: (e.innerText || '').slice(0, 300),
                        rect: rect(e), style: style(e), inModal: !!(modal && modal.contains(e)),
                        hitAtCenter: hit(e), chain: chain(e, 14)};
            });
            const modals = [...document.querySelectorAll('[data-e2e="modal-video-container"]')].map((e, idx) => {
                return {idx: idx, cls: cls(e).slice(0, 160), rect: rect(e), style: style(e),
                        textHead: (e.innerText || '').slice(0, 100), commentsInside: e.querySelectorAll('[data-e2e="comment-item"]').length};
            });
            const feeds = [...document.querySelectorAll('[data-e2e="feed-active-video"]')].map((e, idx) => {
                const m = cls(e).match(/video_(\d+)/);
                return {idx: idx, videoId: m ? m[1] : '', cls: cls(e).slice(0, 220), rect: rect(e), style: style(e),
                        inModal: !!(modal && modal.contains(e)), commentsInside: e.querySelectorAll('[data-e2e="comment-item"]').length,
                        inputInside: e.querySelectorAll('[class*="comment-input"]').length};
            });
            const icons = [...document.querySelectorAll('[data-e2e="feed-comment-icon"]')].map((e, idx) => {
                return {idx: idx, tag: e.tagName, cls: cls(e).slice(0, 160), rect: rect(e), style: style(e), hitAtCenter: hit(e)};
            });
            const tabs = [...document.querySelectorAll('[role="tab"]')].map((e, idx) => {
                const h = hit(e);
                return {idx: idx, text: (e.innerText || '').trim(), cls: cls(e).slice(0, 200),
                        selected: /\bsemi-tabs-tab-active\b/.test(cls(e)),
                        ariaSelected: e.getAttribute('aria-selected') || '',
                        rect: rect(e), style: style(e),
                        hitAtCenter: h, hitOwn: !!(h && h.isSelfOrInsideTarget)};
            });
            const items = [...document.querySelectorAll('[data-e2e="comment-item"]')];
            const ae = document.activeElement;
            return {url: location.href, viewport: {w: innerWidth, h: innerHeight},
                    active: ae ? {tag: ae.tagName, cls: cls(ae).slice(0, 160), contenteditable: (ae.getAttribute && ae.getAttribute('contenteditable')) || '', text: (ae.innerText || '').slice(0, 120)} : null,
                    counts: {inputs: inputs.length, modals: modals.length, activeFeeds: feeds.length, commentItems: items.length,
                             commentItemsInModal: items.filter(e => modal && modal.contains(e)).length,
                             tabs: tabs.length, activeTabs: tabs.filter(t => t.selected).map(t => t.text)},
                    inputs: inputs, modals: modals, feeds: feeds, icons: icons, tabs: tabs};
        }"""

        def snapshot():
            try:
                return self.page.evaluate(js)
            except Exception as e:
                return {"error": "%s: %s" % (type(e).__name__, e)}

        act = (action or "snapshot").strip()
        if act == "snapshot":
            return {"ok": True, "action": act, "snapshot": snapshot()}
        if act != "click_feed_comment":
            return {"ok": False, "error": "未知只读探针动作: %s" % act}
        out = {"ok": False, "action": act}
        shot_dir = os.path.join(_BASE, "logs", "ui_probe")
        stamp = time.strftime("%Y%m%d_%H%M%S") + "_" + str(int(time.time() * 1000) % 1000).zfill(3)
        try:
            os.makedirs(shot_dir, exist_ok=True)
        except Exception:
            pass
        try:
            out["before"] = snapshot()
            try:
                p_before = os.path.join(shot_dir, stamp + "_before.png")
                self.page.screenshot(path=p_before)
                out["before_shot"] = p_before
            except Exception as e:
                out["before_shot_error"] = str(e)
            cands = self.page.evaluate(r"""() => {
                const out = [];
                const icons = [...document.querySelectorAll('[data-e2e="feed-comment-icon"]')];
                for (let i = 0; i < icons.length; i++) {
                    const e = icons[i]; const r = e.getBoundingClientRect(); const cs = getComputedStyle(e);
                    if (r.width < 10 || r.height < 10 || r.x < 0 || r.y < 0 || r.right > innerWidth || r.bottom > innerHeight) continue;
                    if (cs.display === 'none' || cs.visibility === 'hidden' || Number(cs.opacity) === 0) continue;
                    const t = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
                    if (!(t && (t === e || e.contains(t)))) continue;
                    out.push({i: i, x: r.x + r.width / 2, y: r.y + r.height / 2, w: r.width, h: r.height});
                }
                return out;
            }""")
            out["candidates"] = cands
            if not cands:
                out["error"] = "没找到中心点可命中的首页评论图标"
                return out
            c = cands[0]
            self.page.mouse.click(c["x"], c["y"])
            self.page.wait_for_timeout(2500)
            out["clicked"] = {"x": round(c["x"], 1), "y": round(c["y"], 1), "w": round(c["w"], 1), "h": round(c["h"], 1)}
            out["after"] = snapshot()
            try:
                p_after = os.path.join(shot_dir, stamp + "_after.png")
                self.page.screenshot(path=p_after)
                out["after_shot"] = p_after
            except Exception as e:
                out["after_shot_error"] = str(e)
            out["ok"] = True
            return out
        except Exception as e:
            out["error"] = "%s: %s" % (type(e).__name__, e)
            return out

    def notice_probe(self) -> dict:
        """只读探针：读互动消息面板每行的文本、属性和 React 数据里的编号候选。"""
        try:
            return self.page.evaluate(r"""() => {
                const root = document.querySelector('[data-e2e="listDlgTest-container"]');
                if (!root) return {ok:false, reason:'no_panel', url: location.href};
                const rows = [...root.querySelectorAll('[tabindex]')];
                const out = [];
                const seen = new Set();
                const short = (v, d=0) => {
                    if (v == null) return v;
                    const t = typeof v;
                    if (t === 'string') return v.length > 160 ? v.slice(0,160)+'…' : v;
                    if (t === 'number' || t === 'boolean') return v;
                    if (t === 'function') return '[fn]';
                    if (d > 2) return '[deep]';
                    if (Array.isArray(v)) return v.slice(0,5).map(x=>short(x,d+1));
                    if (t === 'object') {
                        const o = {}; let n=0;
                        for (const k of Object.keys(v)) {
                            if (n++ >= 25) break;
                            if (/^(children|_owner|_store|stateNode|return|child|sibling|alternate|ref|updateQueue|dependencies|memoizedState|memoizedProps|pendingProps|elementType|type|key|index|actualDuration|actualStartTime|selfBaseDuration|treeBaseDuration|_debugInfo|_debugOwner|_debugSource|_debugNeedsRemount|_debugHookTypes)$/.test(k)) continue;
                            try { o[k] = short(v[k], d+1); } catch(e) { o[k] = '[err]'; }
                        }
                        return o;
                    }
                    return String(v);
                };
                for (const r of rows) {
                    if (seen.has(r)) continue; seen.add(r);
                    const item = {tag:r.tagName, cls:(typeof r.className==='string'?r.className:'').slice(0,100), id:r.id||'', text:(r.innerText||'').slice(0,160), attrs:{}};
                    for (const a of r.attributes||[]) if (a.name.startsWith('data-')||a.name==='aria-label'||a.name==='title'||a.name==='role'||a.name==='tabindex') item.attrs[a.name]=(a.value||'').slice(0,100);
                    const fk = Object.keys(r).filter(k=>k.startsWith('__reactFiber$')||k.startsWith('__reactProps$')||k.startsWith('__reactInternalInstance$'));
                    item.fiberKeys = fk.map(k=>k.slice(0,30));
                    for (const k of fk) {
                        if (k.startsWith('__reactProps$')) { try { item.props = short(r[k]); } catch(e) { item.props='[err]'; } }
                        if (k.startsWith('__reactFiber$')) {
                            try {
                                let f = r[k]; const chain=[];
                                for (let i=0;i<10 && f;i++,f=f.return) {
                                    const p = f.memoizedProps || f.pendingProps;
                                    if (p && typeof p==='object') {
                                        const keys = Object.keys(p).filter(x=>!/^(children|ref|key|style|className|on[A-Z])$/.test(x));
                                        if (keys.length) chain.push({level:i, keys:keys.slice(0,20), sample:short(p)});
                                    }
                                }
                                item.fiberChain = chain;
                            } catch(e) { item.fiberChain='[err]'; }
                        }
                    }
                    out.push(item);
                }
                return {ok:true, url:location.href, rowCount:rows.length, rows:out};
            }""")
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def notice_open_test(self) -> dict:
        """只读探针：试 hover/click 打开互动消息面板。"""
        def is_open():
            try:
                return bool(self.page.evaluate(
                    "() => { const d=document.querySelector('[data-e2e=\"listDlgTest-container\"]');"
                    " return !!(d && (d.offsetParent || d.getClientRects().length)); }"
                ))
            except Exception:
                return False

        out = {"url": self.page.url, "already": is_open()}
        if out["already"]:
            try:
                self.page.mouse.move(10, 10)
                self.page.wait_for_timeout(1200)
                out["closed_by_move"] = not is_open()
            except Exception as e:
                out["move_error"] = str(e)
        if is_open():
            return out
        try:
            loc = self.page.get_by_text("通知", exact=True)
            out["text_count"] = loc.count()
            if loc.count():
                el = loc.first
                out["tag"] = el.evaluate("e => e.tagName")
                out["outer"] = el.evaluate("e => (e.outerHTML||'').slice(0,600)")
                try:
                    el.hover(timeout=5000)
                    self.page.wait_for_timeout(1500)
                    out["hover_open"] = is_open()
                except Exception as e:
                    out["hover_error"] = str(e)
                if not out.get("hover_open"):
                    try:
                        el.locator("xpath=..").hover(timeout=5000)
                        self.page.wait_for_timeout(1500)
                        out["parent_hover_open"] = is_open()
                    except Exception as e:
                        out["parent_hover_error"] = str(e)
                if not out.get("hover_open") and not out.get("parent_hover_open"):
                    try:
                        el.click(timeout=5000)
                        self.page.wait_for_timeout(1500)
                        out["click_open"] = is_open()
                    except Exception as e:
                        out["click_error"] = str(e)
        except Exception as e:
            out["error"] = str(e)
        return out

    def self_uid_probe(self) -> dict:
        """只读探针：找当前登录账号自己的 sec_uid/uid 候选。"""
        try:
            return self.page.evaluate(r"""() => {
                const out = {url: location.href, storeKeys: [], candidates: [], navLinks: [], curLoginUserInfo: null, userProfileStoreKeys: [], sampleKeys: [], sample: null};
                try { out.storeKeys = Object.keys(window.userInfoStore || {}); } catch(e) {}
                try {
                    const c = (window.userInfoStore && window.userInfoStore.curLoginUserInfo) || {};
                    out.curLoginUserInfo = {keys: Object.keys(c), uid: c.uid, sec_uid: c.sec_uid, secUid: c.secUid, unique_id: c.unique_id, uniqueId: c.uniqueId, nickname: c.nickname, nickName: c.nickName, short_id: c.short_id, shortId: c.shortId};
                } catch(e) { out.curLoginError = String(e); }
                try { out.userProfileStoreKeys = Object.keys((window.userInfoStore && window.userInfoStore.userProfileStore) || {}); } catch(e) {}
                try {
                    const m = window.userInfoStore && window.userInfoStore.usersInfoMap;
                    if (m) {
                        const keys = Object.keys(m);
                        if (keys.length) {
                            const first = m[keys[0]] || {};
                            out.sampleKeys = Object.keys(first);
                            out.sample = first;
                        }
                        for (const k of keys) {
                            const v = m[k] || {};
                            out.candidates.push({key:k, uid:v.uid, sec_uid:v.sec_uid, secUid:v.secUid, unique_id:v.unique_id, uniqueId:v.uniqueId, nickname:v.nickname, nickName:v.nickName});
                        }
                    }
                } catch(e) { out.mapError = String(e); }
                try {
                    document.querySelectorAll('a[href*="/user/"]').forEach(a => {
                        const r = a.getBoundingClientRect();
                        if (r.y < 180 && r.width > 0 && r.height > 0) out.navLinks.push({href:a.getAttribute('href'), x:Math.round(r.x), y:Math.round(r.y), w:Math.round(r.width), h:Math.round(r.height), cls:(typeof a.className==='string'?a.className:'').slice(0,80)});
                    });
                } catch(e) {}
                return out;
            }""")
        except Exception as e:
            return {"error": str(e)}

    def at_probe(self, modal_id: str = "7698682598307220187", query: str = "克") -> dict:
        """只读探针：在评论输入框打一个 @，看会不会出选人下拉；不发布，最后清空并关页。"""
        out = {"modal_id": modal_id}
        try:
            self._open_video_page(modal_id)
            self.comments_for(modal_id, 1)
            inputs = self.page.locator('[class*="comment-input"]:visible')
            out["input_count"] = inputs.count()
            inp = inputs.first
            box = inp.bounding_box()
            out["box"] = box
            if box:
                self.page.mouse.click(box["x"] + box["width"] * 0.4, box["y"] + box["height"] / 2)
                self.page.wait_for_timeout(800)
            ed = inp.locator('[contenteditable="true"]')
            out["editors_after_click"] = ed.count()
            if not ed.count():
                ed = self.page.locator('[contenteditable="true"]:visible')
                out["visible_editors_after_click"] = ed.count()
            if not ed.count():
                out["input_html"] = inp.evaluate("e => (e.outerHTML||'').slice(0,800)")
                return out
            editor = ed.first
            editor.click()
            self.page.wait_for_timeout(500)
            self.page.keyboard.type("@")
            self.page.wait_for_timeout(1800)
            out["after_at"] = self.page.evaluate(r"""() => {
                const out = [];
                const els = [...document.querySelectorAll('div,ul,li,section')].filter(el => {
                    const r = el.getBoundingClientRect();
                    if (r.width < 80 || r.height < 20) return false;
                    const cs = getComputedStyle(el);
                    if (cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0') return false;
                    const t = (el.innerText || '').trim();
                    return t && t.length < 500 && /@|克鱼|Q|用户|搜索/.test(t);
                });
                for (const el of els.slice(0, 40)) {
                    const r = el.getBoundingClientRect();
                    out.push({tag:el.tagName, cls:(typeof el.className==='string'?el.className:'').slice(0,80), text:(el.innerText||'').slice(0,200), x:Math.round(r.x), y:Math.round(r.y), w:Math.round(r.width), h:Math.round(r.height)});
                }
                return out;
            }""")
            self.page.keyboard.type(query)
            self.page.wait_for_timeout(1800)
            out["after_at_ke"] = self.page.evaluate(r"""() => {
                const out = [];
                const els = [...document.querySelectorAll('div,ul,li,section')].filter(el => {
                    const r = el.getBoundingClientRect();
                    if (r.width < 80 || r.height < 20) return false;
                    const cs = getComputedStyle(el);
                    if (cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0') return false;
                    const t = (el.innerText || '').trim();
                    return t && t.length < 500 && /@|克鱼|Q|用户|搜索/.test(t);
                });
                for (const el of els.slice(0, 40)) {
                    const r = el.getBoundingClientRect();
                    out.push({tag:el.tagName, cls:(typeof el.className==='string'?el.className:'').slice(0,80), text:(el.innerText||'').slice(0,200), x:Math.round(r.x), y:Math.round(r.y), w:Math.round(r.width), h:Math.round(r.height)});
                }
                return out;
            }""")
            try:
                out["editor_after_at_ke"] = editor.inner_text(timeout=1000)
            except Exception as e:
                out["editor_text_error"] = str(e)
            out["near_after_at_ke"] = self.page.evaluate(r"""() => {
                const out = [];
                const ed = document.querySelector('[contenteditable="true"]');
                const er = ed ? ed.getBoundingClientRect() : {top:0,bottom:900};
                const els = [...document.querySelectorAll('div,ul,li,span')].filter(el => {
                    const r = el.getBoundingClientRect();
                    if (r.width < 30 || r.height < 14) return false;
                    if (r.bottom < er.top - 600 || r.top > er.bottom + 100) return false;
                    const cs = getComputedStyle(el);
                    if (cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0') return false;
                    const t = (el.innerText || '').trim();
                    const cls = (typeof el.className === 'string' ? el.className : '');
                    return (t.includes('克鱼斯汀娜') || /mention|suggest|dropdown|popup|listbox|option|at-list|atList/i.test(cls)) && t.length < 300;
                });
                for (const el of els.slice(0, 30)) {
                    const r = el.getBoundingClientRect();
                    out.push({tag:el.tagName, cls:(typeof el.className==='string'?el.className:'').slice(0,100), text:(el.innerText||'').slice(0,200), x:Math.round(r.x), y:Math.round(r.y), w:Math.round(r.width), h:Math.round(r.height)});
                }
                return out;
            }""")
            try:
                self.page.screenshot(path=r"C:\Users\啊\Documents\deepseek-harness\工作区\(3)astrbot运维组\.research\comment_notice_listen_20261230\at_probe_editor.png")
                out["screenshot"] = "saved"
            except Exception as e:
                out["screenshot_error"] = str(e)
            out["near_all"] = self.page.evaluate(r"""() => {
                const out = [];
                const els = [...document.querySelectorAll('div,ul,li,span,button')].filter(el => {
                    const r = el.getBoundingClientRect();
                    if (r.width < 30 || r.width > 500 || r.height < 14 || r.height > 120) return false;
                    if (r.x < 700 || r.x > 1400 || r.y < 300 || r.y > 850) return false;
                    const cs = getComputedStyle(el);
                    if (cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0') return false;
                    const t = (el.innerText || '').trim();
                    return t.length > 0 && t.length < 120;
                });
                for (const el of els.slice(0, 60)) {
                    const r = el.getBoundingClientRect();
                    out.push({tag:el.tagName, cls:(typeof el.className==='string'?el.className:'').slice(0,100), role:el.getAttribute('role')||'', text:(el.innerText||'').slice(0,120), x:Math.round(r.x), y:Math.round(r.y), w:Math.round(r.width), h:Math.round(r.height)});
                }
                return out;
            }""")
            out["roles"] = self.page.evaluate(r"""() => {
                const out = [];
                document.querySelectorAll('[role="listbox"],[role="option"],[role="menu"],[role="menuitem"],[role="tooltip"]').forEach(el => {
                    const r = el.getBoundingClientRect();
                    if (r.width < 10 || r.height < 10) return;
                    out.push({tag:el.tagName, cls:(typeof el.className==='string'?el.className:'').slice(0,100), role:el.getAttribute('role'), text:(el.innerText||'').slice(0,200), x:Math.round(r.x), y:Math.round(r.y), w:Math.round(r.width), h:Math.round(r.height)});
                });
                return out;
            }""")
            try:
                out["editor_parent_html"] = editor.evaluate("e => (e.parentElement && e.parentElement.outerHTML || '').slice(0,1500)")
            except Exception as e:
                out["editor_parent_error"] = str(e)
            out["mention_list"] = self.page.evaluate(r"""() => {
                const list = document.querySelector('[id^="mentions-list"]');
                const opts = [...document.querySelectorAll('[id^="mention-option"]')];
                return {listId: list ? list.id : '', listText: list ? (list.innerText || '').slice(0, 500) : '', listHtml: list ? (list.outerHTML || '').slice(0, 1500) : '', options: opts.map(o => ({id: o.id, text: (o.innerText || '').slice(0, 100), html: (o.outerHTML || '').slice(0, 300)}))};
            }""")
            if query == "Q":
                try:
                    cands = self.page.get_by_text("Q", exact=True)
                    out["q_count"] = cands.count()
                    for i in range(cands.count()):
                        b = cands.nth(i).bounding_box()
                        out["q_%d_box" % i] = b
                        if b and b["y"] > 600 and b["x"] > 900:
                            cands.nth(i).click()
                            self.page.wait_for_timeout(500)
                            out["clicked_q"] = True
                            out["editor_after_select"] = editor.inner_text(timeout=1000)
                            break
                except Exception as e:
                    out["q_select_error"] = str(e)
            try:
                opt = self.page.locator('[id^="mention-option"]').first
                if opt.count():
                    opt.click()
                    self.page.wait_for_timeout(500)
                    out["editor_after_select"] = editor.inner_text(timeout=1000)
            except Exception as e:
                out["select_error"] = str(e)
            try:
                self.page.keyboard.press("Control+A")
                self.page.keyboard.press("Backspace")
                self.page.wait_for_timeout(300)
                out["editor_after_clear"] = editor.inner_text(timeout=1000)
            except Exception as e:
                out["clear_error"] = str(e)
            try:
                self._click_close_detail()
            except Exception as e:
                out["close_error"] = str(e)
            return out
        except Exception as e:
            return {"error": str(e), **out}

    def _notice_panel_open(self) -> bool:
        try:
            return bool(self.page.evaluate(
                "() => { const d=document.querySelector('[data-e2e=\"listDlgTest-container\"]');"
                " return !!(d && (d.offsetParent || d.getClientRects().length)); }"
            ))
        except Exception:
            return False

    def _open_notice_panel(self) -> bool:
        if self._notice_panel_open():
            return True
        try:
            loc = self.page.get_by_text("通知", exact=True)
            if loc.count():
                loc.first.hover(timeout=5000)
                self.page.wait_for_timeout(1500)
                return self._notice_panel_open()
        except Exception as e:
            self._log("打开互动消息面板失败: %s" % e)
        return False

    def notice_list(self) -> dict:
        """打开互动消息面板，返回每条通知的原始 notice 数据（含 nid_str）。读完把鼠标挪开，让面板收起。"""
        if not self._open_notice_panel():
            return {"ok": False, "reason": "no_panel", "url": self.page.url}
        try:
            res = self.page.evaluate(r"""() => {
                const root = document.querySelector('[data-e2e="listDlgTest-container"]');
                if (!root) return {ok:false, reason:'no_panel', url:location.href};
                const rows = [...root.querySelectorAll('[tabindex]')];
                const out = [];
                for (const r of rows) {
                    const fk = Object.keys(r).find(k => k.startsWith('__reactFiber$'));
                    if (!fk) continue;
                    let f = r[fk]; let notice = null;
                    for (let i=0;i<12 && f;i++,f=f.return) {
                        const p = f.memoizedProps || f.pendingProps;
                        if (p && p.notice && p.notice.nid_str) { notice = p.notice; break; }
                    }
                    if (notice) out.push(notice);
                }
                return {ok:true, url:location.href, items:out};
            }""")
        except Exception as e:
            res = {"ok": False, "error": str(e)}
        try:
            self.page.mouse.move(640, 450)
            self.page.wait_for_timeout(600)
            if self._notice_panel_open():
                self.page.mouse.move(500, 500)
                self.page.wait_for_timeout(600)
            res["panel_closed"] = not self._notice_panel_open()
        except Exception as e:
            res["panel_close_error"] = str(e)
        return res

    def notice_open(self, nid_str: str) -> dict:
        """点开指定 nid_str 的通知，等视频详情/评论区出现。"""
        nid = str(nid_str or "").strip()
        if not nid:
            return {"ok": False, "error": "缺少通知编号"}
        if not self._open_notice_panel():
            return {"ok": False, "reason": "no_panel", "url": self.page.url}
        try:
            idx = self.page.evaluate(r"""(nid) => {
                const root = document.querySelector('[data-e2e="listDlgTest-container"]');
                if (!root) return -1;
                const rows = [...root.querySelectorAll('[tabindex]')];
                for (let i=0;i<rows.length;i++) {
                    const r = rows[i];
                    const fk = Object.keys(r).find(k => k.startsWith('__reactFiber$'));
                    if (!fk) continue;
                    let f = r[fk];
                    for (let j=0;j<12 && f;j++,f=f.return) {
                        const p = f.memoizedProps || f.pendingProps;
                        if (p && p.notice && p.notice.nid_str === nid) {
                            let el = r;
                            for (let k=0;k<10 && el;k++,el=el.parentElement) {
                                const rect = el.getBoundingClientRect();
                                if (rect.width > 200 && rect.height > 40) {
                                    el.setAttribute('data-notice-nid', nid);
                                    return i;
                                }
                            }
                            r.setAttribute('data-notice-nid', nid);
                            return i;
                        }
                    }
                }
                return -1;
            }""", nid)
            if idx is None or idx < 0:
                return {"ok": False, "reason": "not_found", "nid_str": nid}
            row = self.page.locator('[data-notice-nid="%s"]' % nid).first
            info = row.evaluate("e => ({tag:e.tagName, cls:(typeof e.className==='string'?e.className:'').slice(0,80), text:(e.innerText||'').slice(0,80)})")
            row.click()
            self.page.wait_for_timeout(3500)
            return {"ok": True, "nid_str": nid, "row": info, "url": self.page.url, "comment_open": self._comment_panel_open()}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def read_floor(self) -> dict:
        """读当前评论区第一楼（顶层 + 楼中楼）和视频标题/作者。"""
        try:
            return self.page.evaluate(r"""() => {
                const modal = document.querySelector('[data-e2e="modal-video-container"]');
                if (!modal) return {ok:false, reason:'no_modal', url:location.href};
                const descEl = modal.querySelector('[data-e2e="video-desc"]');
                const desc = descEl ? (descEl.innerText || '').trim() : '';
                const avatar = modal.querySelector('a[data-e2e="video-avatar"]');
                const authorHref = avatar ? (avatar.getAttribute('href') || '') : '';
                const selfSec = (window.userInfoStore && window.userInfoStore.curLoginUserInfo && window.userInfoStore.curLoginUserInfo.sec_uid) || '';
                const items = [...modal.querySelectorAll('[data-e2e="comment-item"]')];
                const top = items.find(el => !el.parentElement.closest('[data-e2e="comment-item"]'));
                if (!top) return {ok:false, reason:'no_comment', url:location.href, desc, authorHref, selfSec};
                const floor = [top, ...items.filter(el => el !== top && top.contains(el))];
                const out = [];
                for (const el of floor) {
                    const lines = (el.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
                    const links = [...el.querySelectorAll('a[href*="/user/MS4wLjAB"]')].map(a => ({href:a.getAttribute('href') || '', text:(a.innerText || '').trim().slice(0, 80)}));
                    const parentEl = el.parentElement ? el.parentElement.closest('[data-e2e="comment-item"]') : null;
                    const parentIndex = parentEl ? floor.indexOf(parentEl) : -1;
                    let likes = '';
                    const st = el.querySelector('[class*="comment-item-stats-container"]');
                    if (st) {
                        const first = ((st.innerText || '').split('\n').map(s => s.trim()).filter(Boolean)[0]) || '';
                        if (/^\d[\d,\.]*\s*(万|w|W)?$/.test(first)) likes = first;
                    }
                    out.push({lines, links, parentIndex, likes});
                }
                return {ok:true, url:location.href, desc, authorHref, selfSec, items:out};
            }""")
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def begin_comment_task(self) -> dict:
        self._busy = int(getattr(self, "_busy", 0)) + 1
        return {"ok": True, "busy": self._busy}

    def end_comment_task(self) -> dict:
        self._busy = max(0, int(getattr(self, "_busy", 1)) - 1)
        return {"ok": True, "busy": self._busy}

    # 本地补丁(tasklease_20270101)：整轮任务占用牌。旧的 comment_task 计数仅留作兼容。
    def task_lease_acquire(self, owner: str, token: str = "") -> dict:
        """非阻塞拿牌：仅同 owner+同 token 的重复请求幂等返回原牌；其它占用一律 busy。"""
        owner = str(owner or "").strip()
        if not owner:
            return {"ok": False, "error": "owner required"}
        token = str(token or "")
        cur = getattr(self, "_task_lease", None)
        if cur is not None:
            # 客户端自报 token：第一次可能已发牌但响应丢了，同 owner+同 token 重试直接认回原牌。
            if token and cur.get("owner") == owner and str(cur.get("token") or "") == token:
                self._log("task_lease: retry(already) owner=%s token=%s" % (owner, token))
                return {"ok": True, "owner": owner, "token": token, "already": True}
            return {"ok": False, "busy": True, "owner": cur.get("owner", "")}
        if int(getattr(self, "_busy", 0)) > 0:
            return {"ok": False, "busy": True, "owner": ""}
        if token:
            self._log("task_lease: acquire(client token) owner=%s token=%s" % (owner, token))
        else:
            # 旧调用不传 token：保留旧式服务端生成（单调序号防同刻重值）。
            seq = int(getattr(self, "_task_lease_seq", 0)) + 1
            self._task_lease_seq = seq
            token = "%s:%d:%d" % (owner, time.time_ns(), seq)
            self._log("task_lease: acquire(server token) owner=%s token=%s" % (owner, token))
        self._task_lease = {"owner": owner, "token": token, "since": time.time()}
        return {"ok": True, "owner": owner, "token": token}

    def task_lease_release(self, token: str) -> dict:
        """按 token 释放；不匹配时不能释放别人的牌；无牌/重复释放均幂等返回 ok。"""
        cur = getattr(self, "_task_lease", None)
        if cur is None:
            return {"ok": True, "released": False}
        if not token or str(cur.get("token") or "") != str(token):
            self._log("task_lease: release 被拒（token_mismatch）当前 owner=%s" % cur.get("owner"))
            return {
                "ok": False,
                "released": False,
                "reason": "token_mismatch",
                "owner": cur.get("owner"),
            }
        self._task_lease = None
        self._log("task_lease: release owner=%s token=%s" % (cur.get("owner"), token))
        return {"ok": True, "released": True, "owner": cur.get("owner")}

    def _dm_allowed_while_lease(self) -> bool:
        """仅 recv 自己持牌时放行私信读/卡片解析；comment/browse 持牌照旧拦私信。"""
        cur = getattr(self, "_task_lease", None)
        return bool(cur) and cur.get("owner") == "recv"

    def close_detail(self) -> dict:
        try:
            found = self.page.evaluate(r"""() => {
                const els = [...document.querySelectorAll('button,[role="button"],div,span,svg')].filter(el => {
                    const r = el.getBoundingClientRect();
                    if (r.width < 10 || r.height < 10) return false;
                    if (r.x > 220 || r.y > 260) return false;
                    const label = (el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('title') || '') + ' ' + (typeof el.className === 'string' ? el.className : '');
                    const text = (el.innerText || '').trim();
                    return /关闭|close|×|✕|✖/.test(label) || text === '×' || text === '✕';
                });
                if (!els.length) return null;
                const el = els[0];
                el.setAttribute('data-close-x', '1');
                return {tag: el.tagName, cls: (typeof el.className === 'string' ? el.className : '').slice(0, 80), label: (el.getAttribute('aria-label') || el.getAttribute('title') || '').slice(0, 80)};
            }""")
            if found:
                self.page.locator('[data-close-x="1"]').first.click()
                self.page.wait_for_timeout(1200)
                if "modal_id=" not in (self.page.url or ""):
                    return {"ok": True, "url": self.page.url, "via": "dom", "clicked": found}
            for xy in [(53, 84), (105, 123), (65, 155)]:
                self.page.mouse.click(xy[0], xy[1])
                self.page.wait_for_timeout(1200)
                if "modal_id=" not in (self.page.url or ""):
                    return {"ok": True, "url": self.page.url, "via": "coord", "xy": list(xy)}
            return {"ok": False, "error": "close failed", "url": self.page.url}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # 本地补丁(replypick_20270101)：只在当前作品详情层内选评论输入框外层容器，
    # 避免通知打开作品详情时选到底层首页推荐流里被盖住的输入框。
    _REPLY_INPUT_PICK_JS = r"""(mid) => {
        const out = {ok: false, reason: "", scope: "", inModal: false, path: location.pathname || "",
                     modalCount: 0, matchedModals: 0, rect: null, cls: "", text: ""};
        const m = String(mid || "").trim();
        const visible = (el) => {
            const r = el.getBoundingClientRect();
            if (!(r.width > 0 && r.height > 0)) return false;
            const cs = window.getComputedStyle(el);
            if (cs.display === "none" || cs.visibility === "hidden") return false;
            if (parseFloat(cs.opacity || "1") <= 0) return false;
            return true;
        };
        const findInput = (root) => {
            for (const el of root.querySelectorAll('[class*="comment-input-container"]')) {
                if (!visible(el)) continue;
                const r = el.getBoundingClientRect();
                let top = null;
                try { top = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2); } catch (err) { top = null; }
                if (!(top && (top === el || el.contains(top)))) continue;
                return el;
            }
            return null;
        };
        try {
            document.querySelectorAll('[data-dy-reply-target]').forEach(e => e.removeAttribute('data-dy-reply-target'));
            if (!m) { out.reason = "缺少作品编号"; return out; }
            const modals = [...document.querySelectorAll('[data-e2e="modal-video-container"]')].filter(visible);
            let root = null;
            if (modals.length) {
                out.inModal = true;
                out.modalCount = modals.length;
                const want = "video_" + m;
                const matched = modals.filter(mo =>
                    [...mo.querySelectorAll('[data-e2e="feed-active-video"]')].some(v => v.classList.contains(want)));
                out.matchedModals = matched.length;
                if (!matched.length) { out.reason = "可见作品浮层里没有当前目标视频 " + m; return out; }
                for (let i = matched.length - 1; i >= 0 && !root; i--) root = findInput(matched[i]);
                out.scope = "modal";
            } else {
                const esc = m.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
                if (!new RegExp("^/(?:video|note)/" + esc + "/?$").test(out.path)) {
                    out.reason = "没有可见作品浮层，当前也不是 /video|/note/<mid> 整页详情";
                    return out;
                }
                root = findInput(document.body);
                out.scope = "fullpage";
            }
            if (!root) {
                out.reason = (out.scope === "modal" ? "当前目标作品浮层里" : "整页详情里")
                    + "没有可见且中心未被遮挡的评论输入框外层容器";
                return out;
            }
            root.setAttribute('data-dy-reply-target', '1');
            const r = root.getBoundingClientRect();
            out.ok = true;
            out.rect = {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height)};
            out.cls = (typeof root.className === 'string' ? root.className : '').slice(0, 160);
            out.text = (root.innerText || '').trim().slice(0, 80);
            return out;
        } catch (e) {
            out.ok = false;
            out.reason = "JS异常: " + (e && e.message ? e.message : String(e));
            return out;
        }
    }"""

    def _pick_reply_input(self, mid: str):
        """在当前作品详情层内选可见且中心未被遮挡的评论输入框外层容器。

        返回 (locator_or_None, info)。选不到时 locator 为 None，调用方不得回退到全局第一个输入框。
        """
        info = {"ok": False, "reason": "未执行"}
        try:
            res = self.page.evaluate(self._REPLY_INPUT_PICK_JS, str(mid or "").strip())
            if isinstance(res, dict):
                info = res
        except Exception as e:
            info = {"ok": False, "reason": "evaluate异常: %s: %s" % (type(e).__name__, e)}
        if info.get("ok"):
            rule = self.page.locator('[data-dy-reply-target="1"]')
            self._log("reply_input: 选中 scope=%s inModal=%s path=%s modal=%s/%s rect=%s cls=%s 文本=%r" % (
                info.get("scope"), info.get("inModal"), str(info.get("path") or "")[:80],
                info.get("matchedModals"), info.get("modalCount"), info.get("rect"),
                info.get("cls"), str(info.get("text") or "")[:16]))
            return rule, info
        self._log("reply_input: 未选中 mid=%s scope=%s inModal=%s path=%s modal=%s/%s reason=%s" % (
            str(mid or "")[:40], info.get("scope"), info.get("inModal"), str(info.get("path") or "")[:80],
            info.get("matchedModals"), info.get("modalCount"), str(info.get("reason") or "")[:160]))
        return None, info

    def post_detail(self, modal_id: str) -> dict:
        """抓图文作品：正文 + 图片地址（视频作品也会返回正文）。

        本地补丁(notefix_20261204)：完全照 comments_for（看视频那条路）抄——
        页面不是这个作品就 _open_video_page 直开（同一条路、同一套就绪等待），
        原地读，不关页、不回推荐流。原来另开临时页：临时页上弹窗不渲染，
        qualifying 的 img 全是背后精选流的卡片封面，图文的"配图描述"整个是错的。
        """
        try:
            if modal_id and modal_id not in (self.page.url or ""):
                self._log("post_detail: 当前页不是 %s，先直开作品页" % modal_id)
                self._open_video_page(modal_id)   # 和看视频同一条路：网址校验+就绪等待
            data = self.page.evaluate(r"""() => {
                // 本地补丁(notefixh_20261204)：一切只读浮页容器——外面铺着
                // 推荐流（tos-cn-p 帧图）、侧栏缩略图、聊天面板的历史分享卡片，
                // 全页扫描怎么过滤都会混（dump 实锤）。容器：data-e2e=
                // "modal-video-container"，全页唯一。
                // 图文作品是独立页面（/note/<id>），容器叫 note-detail；
                // 视频浮页还是 modal-video-container，两者互斥。
                const modal = document.querySelector('[data-e2e="modal-video-container"]')
                    || document.querySelector('[data-e2e="note-detail"]');
                if (!modal) {
                    return {desc: "", images: [], hasVideo: false, modal: false};
                }
                // 浮页是纵向 swiper，容器里同时挂着多篇作品的播放器（dump 实锤：
                // 上一条滑到视口上方 y=-180，当前条在视口内）。只取视口内的：
                const inView = (r) => (r.height > 0 && r.bottom > 0 && r.y < innerHeight);
                let descEl = null;
                modal.querySelectorAll('[data-e2e="video-desc"]').forEach(el => {
                    if (descEl) return;
                    const r = el.getBoundingClientRect();
                    if (inView(r)) descEl = el;
                });
                let desc = "";
                if (descEl) desc = (descEl.innerText || '');
                if (!desc) {
                    // 图文页没有 video-desc：innerText 里混着点赞数、作者信息、发布时间，
                    // 正文那一行通常最长（带话题标签），取最长的一行。
                    const lines = (modal.innerText || '').split('\n');
                    let best = '';
                    lines.forEach(function (l) {
                        l = (l || '').trim();
                        if (l.length >= 6 && l.length > best.length) best = l;
                    });
                    desc = best;
                }
                // 同一张图会渲染两份：真实滑块图 + 高斯模糊衬底（同 base id、
                // 衬底更大）。按 ~ 前的 base id 去重，同 id 保留尺寸较小的一份
                // （滑块本图），衬底不要。
                const key = (s) => (s.split('~')[0] || s);
                const cands = {};
                modal.querySelectorAll('img').forEach(im => {
                    const s = im.currentSrc || im.src || '';
                    if (!/^https?:/.test(s)) return;
                    if (/avatar|100x100/i.test(s)) return;
                    const r = im.getBoundingClientRect();
                    if (r.width < 200) return;
                    if (!inView(r)) return;   // 滑到视口外的上下条作品的图不要
                    const k = key(s);
                    const w = r.width;
                    if (!cands[k] || w < cands[k].w) cands[k] = {s: s, w: w};
                });
                const imgs = [];
                for (const k in cands) {
                    if (imgs.indexOf(cands[k].s) < 0) imgs.push(cands[k].s);
                }
                return {
                    desc: (desc || '').trim().slice(0, 2000),
                    images: imgs.slice(0, 9),
                    hasVideo: !!modal.querySelector('video'),
                    modal: true,
                };
            }""")
            data["modal_id"] = modal_id
            return data
        except Exception as e:
            log("抓图文失败:", e)
            return {"desc": "", "images": [], "hasVideo": False}
    def video_file_by_id(self, modal_id: str, out_path: str) -> dict:
        """用已登录的页面直接取视频文件（直链解析失败时的兜底）。"""
        page = None
        try:
            page = self.ctx.new_page()
            page.goto(f"https://www.douyin.com/jingxuan?modal_id={modal_id}",
                      wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(6000)
            urls = page.evaluate(r"""() => {
                const out = [];
                const es = performance.getEntriesByType('resource') || [];
                for (const e of es) {
                    const n = e.name || '';
                    if (!/\.mp4|video\/tos|mime_type=video/.test(n)) continue;
                    if (out.indexOf(n) < 0) out.push(n);
                }
                const v = document.querySelector('video');
                if (v && v.src && v.src.indexOf('blob:') !== 0 && out.indexOf(v.src) < 0) out.push(v.src);
                return out.slice(-3);
            }""")
            log("视频候选地址数=", len(urls))
            for u in reversed(urls or []):
                try:
                    r = page.request.get(u, timeout=120000)
                    if r.status == 200:
                        body = r.body()
                        if len(body) > 1024:
                            with open(out_path, "wb") as f:
                                f.write(body)
                            return {"ok": True, "path": out_path, "size": len(body)}
                        log("地址返回过小:", len(body))
                except Exception as e:
                    log("下载候选失败:", e)
            return {"ok": False, "error": "浏览器也没取到视频文件"}
        except Exception as e:
            log("video_file_by_id 失败:", e)
            return {"ok": False, "error": str(e)}
        finally:
            try:
                if page:
                    page.close()
            except Exception:
                pass

    def video_id_for_title(self, title: str) -> str:
        """按标题查这次刷流缓存里的视频 ID（只查内存，不动页面）。

        匹配规则和插件侧 _match_modal_id 一致：去掉所有空白后，先全等，再互相包含。
        """
        import re as _re

        def norm(x):
            return "".join(str(x or "").split())

        raw = str(title or "")
        clean = _re.sub(r"（[^）]*赞）\s*$", "", raw).strip()
        target = norm(clean)
        if not target:
            return ""
        cards = self._cards or {}
        for k, v in cards.items():
            if norm(k) == target:
                return str((v or {}).get("modal_id") or "")
        for k, v in cards.items():
            nk = norm(k)
            if nk and (target in nk or nk in target):
                return str((v or {}).get("modal_id") or "")
        return ""

    def _comment_panel_open(self) -> bool:
        """浮页上评论区是否已经展开。"""
        try:
            return bool(self.page.evaluate(r"""() => {
                const items = document.querySelectorAll('[data-e2e="comment-item"]');
                for (const it of items) {
                    const r = it.getBoundingClientRect();
                    if (r.width > 200 && r.height > 20) return true;
                }
                return false;
            }"""))
        except Exception:
            return False

    @_busy_guard
    def _open_note_comments(self) -> None:
        """图文独立页默认停在相关推荐，先点开评论页签。"""
        if "/note/" in (self.page.url or ""):
            self.page.get_by_text(re.compile(r"^评论\(\d+\)$")).click()
            self.page.wait_for_timeout(1000)

    def comments_for(self, modal_id: str, top_n: int = 6) -> list:
        """在作品页往下滚就能看到评论，不需要展开、也不用开新标签。

        详情页评论是直接渲染在页面里的，滚一屏读一屏，凑够就停。
        页面不是这条就先直开；真读不到要抛错，不能静默返回空列表——
        上层会把空列表当成「这条没评论」直接把候选丢掉。
        """
        if modal_id and modal_id not in (self.page.url or ""):
            self._log("comments: 当前页不是 %s，先直开作品页" % modal_id)
            self._open_video_page(modal_id)   # 自带网址校验和播放器就绪等待

        is_overlay = "modal_id=" in (self.page.url or "")
        if is_overlay:
            # 浮页：评论区默认收着。
            # 用实测坐标（1280×900 视口，浮层视频宽 944）点右侧评论图标。
            # 不要动态定位：浮页后面还铺着推荐流卡片，它们的评论图标也在右侧、
            # 位置在可视区外，动态定位会选中它们（实测选到过 y=-305，点空）。
            try:
                if self._comment_panel_open():
                    self.page.mouse.click(901, 596)
                    self._log("comments: 先点一下收起残留的评论面板")
                    self.page.wait_for_timeout(600)
                self._settle_before_click(None, buffer_ms=800)
                self.page.mouse.click(901, 596)
                self._log("comments: 点了浮页评论图标 (901,596)")
                self.page.wait_for_timeout(2500)
            except Exception as e:
                self._log("comments: 点浮页评论图标失败 %s" % e)
        self._open_note_comments()
        items = self._scroll_comment_items(top_n, rounds=8)

        if not items:
            try:
                body = self.page.evaluate("() => document.body.innerText") or ""
            except Exception:
                body = ""
            if len(body) < 300:
                raise RuntimeError("评论没加载出来（作品页可能没就绪），不当作没评论")
            # 图文作品常常没有评论区，页面本身是好的：返回空，不报错
            self._log("comments: 页面已就绪但读到 0 条（可能真没评论，或图文无评论区）")
        else:
            self._log("comments: 滚动读到 %d 条" % len(items))

        # 读完了把页面滚回顶部，免得分享图标不在视野里点不到
        try:
            self.page.evaluate("window.scrollTo(0, 0)")
            self.page.wait_for_timeout(500)
        except Exception:
            pass
        return items[:max(1, top_n)]

    SCROLL_COMMENTS_JS = r"""() => {
        const items = [...document.querySelectorAll('[data-e2e="comment-item"], [class*="comment-item"]')];
        let el = items.length ? items[0] : null;
        for (let i = 0; i < 12 && el; i++) {
            const cs = getComputedStyle(el);
            if (el.scrollHeight > el.clientHeight + 20 && /auto|scroll/.test(cs.overflowY)) {
                const before = el.scrollTop;
                el.scrollTop = Math.min(el.scrollHeight, el.scrollTop + Math.max(400, el.clientHeight * 0.8));
                return {moved: el.scrollTop > before, where: 'container', len: items.length};
            }
            el = el.parentElement;
        }
        const y0 = window.scrollY;
        window.scrollBy(0, 700);
        return {moved: window.scrollY > y0, where: 'window', len: items.length};
    }"""

    def _scroll_comments_once(self) -> bool:
        """滚评论列表本身（不是整页）。滚不动就返回 False，让上层收手。"""
        try:
            r = self.page.evaluate(self.SCROLL_COMMENTS_JS) or {}
        except Exception as e:
            self._log("comments: 滚动失败 %s" % e)
            return False
        if not r.get("moved"):
            self._log("comments: 滚不动了（%s，当前 %s 条）" % (r.get("where"), r.get("len")))
        return bool(r.get("moved"))

    def _scroll_comment_items(self, top_n: int, rounds: int = 8) -> list[dict]:
        """滚着读评论条目，带作者和正文，供转发评论按作者+正文定位。

        只认带「3天前·湖南」这种时间行的块，整块父容器和 UI 碎片都会被丢掉。
        """
        import re as _re

        time_re = _re.compile(r"(周|月|天|小时|分钟|刚刚)")
        seen, out = set(), []
        idle = 0
        for _ in range(max(1, rounds)):
            try:
                part = self.page.evaluate(r"""() => [...document.querySelectorAll('[data-e2e="comment-item"], [class*="comment-item"]')]
                    .map(e => {
                        const lines = (e.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
                        let likes = '';
                        const st = e.querySelector('[class*="comment-item-stats-container"]');
                        if (st) {
                            const first = ((st.innerText || '').split('\n')
                                .map(s => s.trim()).filter(Boolean)[0]) || '';
                            if (/^\d[\d,\.]*\s*(万|w|W)?$/.test(first)) likes = first;
                        }
                        if (!likes) {
                            const idx = lines.findIndex(s => /(周|月|天|小时|分钟|刚刚)/.test(s) && s.includes('·'));
                            if (idx >= 0 && idx + 1 < lines.length &&
                                /^\d[\d,\.]*\s*(万|w|W)?$/.test(lines[idx + 1])) likes = lines[idx + 1];
                        }
                        return {text: lines.join('\n'), likes: likes};
                    })
                    .filter(x => (x.text || '').length > 3)""")
            except Exception as e:
                self._log("comments: 读取失败 %s" % e)
                part = []
            for one in part or []:
                raw = (one or {}).get("text", "") if isinstance(one, dict) else str(one or "")
                likes = ((one or {}).get("likes", "") if isinstance(one, dict) else "") or ""
                lines = [s.strip() for s in raw.split("\n") if s.strip()]
                if len(lines) < 3:
                    continue
                author = lines[0].lstrip("@").strip()
                idx = next((i for i, s in enumerate(lines)
                            if time_re.search(s) and "·" in s), -1)
                if idx <= 0 or idx >= len(lines):
                    continue
                body_lines = [
                    s for s in lines[1:idx]
                    if s not in ("...", "作者", "展开", "收起")
                    and s != author
                    and not _re.match(r"^(作者赞过|作者置顶|置顶|展开\s*\d+\s*条回复|收起.*回复)$", s)
                ]
                if not body_lines:
                    continue
                body = max(body_lines, key=len).strip()
                if len(body) < 2:
                    continue
                key = (author, body[:24])
                if key in seen:
                    continue
                seen.add(key)
                out.append({"author": author, "text": body, "time": lines[idx],
                            "likes": likes})
            if len(out) >= top_n:
                break
            # 评论是懒加载的：刚打开作品页那一两秒经常还是空的。
            # 以前「滚不动就 break」，等于只试一次就把「真没评论」定了案。
            if self._scroll_comments_once():
                idle = 0
            else:
                idle += 1
                if idle >= 8:          # 连续 8 轮（约 10 秒）完全没动静才收手
                    self._log("comments: 连续 %d 轮没有新评论，收手" % idle)
                    break
                self.page.wait_for_timeout(800)
            self.page.wait_for_timeout(1200)
        if out:
            _s0 = out[0]
            self._log("comments: 示例 [%s] likes=%r time=%r"
                      % (_s0.get("author", "")[:10], _s0.get("likes", ""), _s0.get("time", "")[:14]))
        # 诊断：看页面里到底存了多少评论节点、多少可见、分布在哪
        try:
            st = self.page.evaluate(r"""() => {
                const all = [...document.querySelectorAll('[data-e2e="comment-item"], [class*="comment-item"]')];
                const vis = all.filter(el => {
                    const r = el.getBoundingClientRect();
                    return r.width >= 100 && r.height >= 20;
                });
                const box = (arr) => {
                    if (!arr.length) return null;
                    let x1 = 1e9, x2 = -1e9, y1 = 1e9, y2 = -1e9;
                    for (const el of arr) {
                        const r = el.getBoundingClientRect();
                        x1 = Math.min(x1, r.x); x2 = Math.max(x2, r.x + r.width);
                        y1 = Math.min(y1, r.y); y2 = Math.max(y2, r.y + r.height);
                    }
                    return [Math.round(x1), Math.round(x2), Math.round(y1), Math.round(y2)];
                };
                const rightPanels = [...document.querySelectorAll('div,section,ul')].filter(el => {
                    const r = el.getBoundingClientRect();
                    if (r.x < innerWidth * 0.55 || r.width < 180 || r.height < 120) return false;
                    const cs = getComputedStyle(el);
                    return el.scrollHeight > el.clientHeight + 20 && /auto|scroll/.test(cs.overflowY);
                }).length;
                return {
                    url: (location.href || '').slice(0, 90),
                    total: all.length,
                    visible: vis.length,
                    visBox: box(vis),
                    allBox: box(all),
                    rightPanels: rightPanels,
                };
            }""") or {}
            self._log("comments: DOM统计 总节点=%s 可见=%s 可见范围=%s 全节点范围=%s 右面板=%s url=%s"
                      % (st.get("total"), st.get("visible"), st.get("visBox"),
                         st.get("allBox"), st.get("rightPanels"), st.get("url")))
        except Exception as e:
            self._log("comments: DOM统计失败 %s" % e)
        return out
    def comments(self, modal_id: str, top_n: int = 8, page=None) -> list[dict]:
        """打开指定视频，抓取评论区的热评。"""
        page = page or self.page
        page.goto(f"https://www.douyin.com/jingxuan?modal_id={modal_id}",
                       wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(4500)

        nums = page.evaluate(r"""() => {
            const out = [];
            document.querySelectorAll('div,span').forEach(el => {
                if (el.children.length) return;
                const t = (el.innerText || '').trim();
                if (!/^\d+(\.\d+)?万?$/.test(t)) return;
                const r = el.getBoundingClientRect();
                if (r.width < 5 || r.x < window.innerWidth * 0.9 || r.y < 300) return;
                out.push({v: t, x: r.x + r.width / 2, y: r.y});
            });
            out.sort((a, b) => a.y - b.y);
            return out.slice(0, 4);
        }""")
        if len(nums) >= 2:
            page.mouse.click(nums[1]["x"], nums[1]["y"] - 28)
            page.wait_for_timeout(4000)

        try:
            diag = page.evaluate(r"""() => ({
                url: (location.href || '').slice(-50),
                items: document.querySelectorAll('[data-e2e="comment-item"]').length,
                rightPanel: [...document.querySelectorAll('div')].filter(el => {
                    const r = el.getBoundingClientRect();
                    return r.x > innerWidth * 0.72 && r.width > 250 && r.width < 400;
                }).length,
                bodyLen: (document.body.innerText || '').length
            })""")
            self._log("comments诊断: %s" % diag)
        except Exception as e:
            self._log("comments诊断失败: %s" % e)

        blocks = page.evaluate(r"""() => {
            const out = [];
            document.querySelectorAll('div').forEach(el => {
                const t = (el.innerText || '').trim();
                if (!t || t.length > 300) return;
                const r = el.getBoundingClientRect();
                if (r.x < window.innerWidth * 0.72 || r.width < 250 || r.width > 400) return;
                if (!t.includes('回复') || !t.includes('分享')) return;
                out.push(t.split('\n').map(s => s.trim()).filter(Boolean).slice(0, 10));
            });
            return out;
        }""")

        import re as _re

        seen = set()
        result = []
        for lines in blocks:
            if len(lines) < 4:
                continue
            author = lines[0]
            time_line = next(
                (x for x in lines if _re.search(r"(周|月|天|小时|分钟|刚刚)", x) and "·" in x), ""
            )
            if not time_line:
                continue
            idx = lines.index(time_line)
            body = [x for x in lines[1:idx] if x not in ("...", "作者", "展开")]
            if not body:
                continue
            text = max(body, key=len)
            likes = ""
            for x in lines[idx + 1:]:
                if _re.match(r"^\d+(\.\d+)?万?$", x):
                    likes = x
                    break
            key = (author, text[:20])
            if key in seen:
                continue
            seen.add(key)
            result.append({"author": author, "text": text, "likes": likes, "time": time_line})
            if len(result) >= top_n:
                break
        return result

    def _settle_before_click(self, loc=None, buffer_ms: int = 1000) -> bool:
        """点之前等页面停下来。

        1) 等 window.scrollY 连续两次一致（不再滚动）
        2) 有元素时，等它的 bounding_box 连续两次一致（布局不再变）
        3) 再留 buffer_ms 作为渲染缓冲
        """
        import time as _t

        t0 = _t.time()
        last = -1
        for _ in range(20):
            try:
                y = int(self.page.evaluate("() => window.scrollY") or 0)
            except Exception:
                y = last
            if y == last:
                break
            last = y
            self.page.wait_for_timeout(100)
        scroll_ms = int((_t.time() - t0) * 1000)

        stable = True
        if loc is not None:
            try:
                p1 = loc.bounding_box()
            except Exception:
                p1 = None
            self.page.wait_for_timeout(400)
            try:
                p2 = loc.bounding_box()
            except Exception:
                p2 = None
            stable = bool(
                p1 and p2 and p1.get("width", 0) > 2
                and abs(p1.get("x", 0) - p2.get("x", 0)) < 1
                and abs(p1.get("y", 0) - p2.get("y", 0)) < 1
            )

        self.page.wait_for_timeout(buffer_ms)
        self._log("share: 点前等待 滚动=%dms 位置稳定=%s 缓冲=%dms" % (scroll_ms, stable, buffer_ms))
        return stable

    def _click_icon_safely(self, loc) -> bool:
        """在元素框内挑一个不会落到 /user/ 链接上的点去点，避开作者头像。"""
        try:
            box = loc.bounding_box()
        except Exception:
            box = None
        if not box or box.get("width", 0) < 4 or box.get("height", 0) < 4:
            try:
                loc.click()
                return True
            except Exception:
                return False
        w, h = box["width"], box["height"]
        cands = [(box["x"] + min(8, w / 4), box["y"] + h / 2),
                 (box["x"] + w / 2, box["y"] + min(6, h / 4))]
        for px, py in cands:
            try:
                safe = self.page.evaluate("""({x, y}) => {
                    const el = document.elementFromPoint(x, y);
                    if (!el) return false;
                    const a = el.closest('a');
                    return !(a && (a.getAttribute('href') || '').includes('/user/'));
                }""", {"x": px, "y": py})
            except Exception:
                safe = False
            if safe:
                self.page.mouse.click(px, py)
                return True
        return False

    def _share_panel_to(self, target: str) -> dict:
        """在已打开的分享面板里点目标联系人。"""
        row = self.page.evaluate(r"""(target) => {
            const rows = [];
            document.querySelectorAll('div').forEach(el => {
                const t = (el.innerText || '').trim();
                if (!t || t.length > 60) return;
                if (!t.includes('分享')) return;
                const r = el.getBoundingClientRect();
                if (r.width < 200 || r.width > 400) return;
                rows.push({text: t.replace(/\n/g, ' | '), x: r.x, y: r.y, w: r.width, h: r.height});
            });
            const hit = rows.find(r => r.text.startsWith(target));
            if (!hit) return null;
            return {x: hit.x + hit.w - 30, y: hit.y + hit.h / 2, text: hit.text};
        }""", target)
        if not row:
            return {"ok": False, "error": f"分享列表里没有「{target}」"}
        self.page.mouse.click(row["x"], row["y"])
        self.page.wait_for_timeout(2500)
        body = self.page.evaluate("() => document.body.innerText")
        ok = ("分享成功" in body) or ("捎句话" in body)
        return {"ok": ok, "row": row["text"]}

    LOCATE_COMMENT_JS = r"""({author, text, scroll}) => {
        const items = [...document.querySelectorAll('[data-e2e="comment-item"], [class*="comment-item"]')];
        const want = (text || '').trim().slice(0, 12);
        let best = null;
        for (const it of items) {
            const t = (it.innerText || '');
            if (author && !t.includes(author)) continue;
            if (want && !t.includes(want)) continue;
            // 取最内层那一块：父容器会把别的评论/回复也包进来，点到它就会转错人
            if (!best || t.length < best.len) best = {el: it, len: t.length, t: t};
        }
        if (!best) return null;
        if (scroll !== false) best.el.scrollIntoView({block: 'center'});
        const r = best.el.getBoundingClientRect();
        return {ix: r.x + r.width / 2, iy: r.y + Math.min(60, r.height / 2),
                top: r.top, left: r.left, w: r.width, h: r.height,
                snippet: best.t.replace(/\s+/g, ' ').slice(0, 80)};
    }"""

    FIND_SHARE_NEAR_JS = r"""({top, left, w, h, author, text}) => {
        const pad = 40;
        const want = (text || '').trim().slice(0, 12);
        const SEL = '[data-e2e="comment-item"], [class*="comment-item"]';

        // 目标评论块：取最内层匹配，和 LOCATE_COMMENT_JS 的判定一致
        let target = null;
        for (const it of [...document.querySelectorAll(SEL)]) {
            const t = it.innerText || '';
            if (author && !t.includes(author)) continue;
            if (want && !t.includes(want)) continue;
            if (!target || t.length < target.t.length) target = {el: it, t: t};
        }

        const leaves = [...document.querySelectorAll('*')]
            .filter(e => !e.children.length && (e.innerText || '').trim() === '分享');

        // ① 最优：按钮就在目标评论块内部
        if (target) {
            for (const el of leaves) {
                const r = el.getBoundingClientRect();
                if (r.width < 2 || r.height < 2) continue;
                if (target.el.contains(el)) {
                    return {x: r.x + r.width / 2, y: r.y + r.height / 2, by: 'inside'};
                }
            }
        }

        // ② 其次：按矩形区域找，但要求它的归属评论就是目标（排除隔壁邻居）
        for (const el of leaves) {
            const r = el.getBoundingClientRect();
            if (r.width < 2 || r.height < 2) continue;
            const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
            if (cx < left - pad || cx > left + w + pad) continue;
            if (cy < top - pad || cy > top + h + pad) continue;
            const owner = el.closest(SEL);
            if (target && owner && owner !== target.el) continue;   // 是别人家的按钮
            return {x: cx, y: cy, by: owner ? 'near-owner' : 'near-detached'};
        }
        return null;
    }"""

    def _find_comment_share_button(self, author: str, text: str, rounds: int = 8):
        """滚着找那条评论，再在它周围找「分享」按钮；找不到返回 None。

        评论的动作栏不一定在评论节点内部，所以分两步：先按作者+正文锁定评论块，
        把鼠标移上去让动作栏稳定，再在评论块的矩形范围内找「分享」。
        """
        for i in range(max(1, rounds)):
            item = None
            try:
                item = self.page.evaluate(self.LOCATE_COMMENT_JS, {"author": author, "text": text})
            except Exception as e:
                self._log("share_comment: 定位评论出错 %s" % e)
            if item:
                self._log("share_comment: 第 %d 轮命中评论 %r" % (i + 1, item.get("snippet")))
                try:
                    self.page.mouse.move(item["ix"], item["iy"])
                    self.page.wait_for_timeout(600)
                except Exception:
                    pass
                # 悬停后动作栏弹出、布局会动：重新量一次评论矩形，
                # 否则下面找「分享」时用的还是悬停前的旧区域，容易框错/框到隔壁。
                try:
                    again = self.page.evaluate(
                        self.LOCATE_COMMENT_JS,
                        {"author": author, "text": text, "scroll": False})
                    if again:
                        item = again
                except Exception as e:
                    self._log("share_comment: 悬停后重新定位失败 %s" % e)
                for attempt in range(2):
                    try:
                        btn = self.page.evaluate(self.FIND_SHARE_NEAR_JS, {
                            "top": item["top"], "left": item["left"],
                            "w": item["w"], "h": item["h"],
                            "author": author, "text": text,
                        })
                    except Exception:
                        btn = None
                    if btn:
                        self._log("share_comment: 找到分享按钮 by=%s at (%d,%d)"
                                  % (btn.get("by"), btn["x"], btn["y"]))
                        # 和分享图标那边一致：先等页面静止再点。
                        # 动作栏是悬停后才挂上去的，带 CSS 过渡；立刻点容易点在
                        # 动画中间的位置上——表现就是"偶尔点错地方"。
                        self._settle_before_click(None, buffer_ms=800)
                        return btn
                    # 动作栏可能是点一下评论才出来
                    try:
                        self.page.mouse.click(item["ix"], item["iy"])
                        self.page.wait_for_timeout(700)
                    except Exception:
                        pass
            try:
                self.page.evaluate("window.scrollBy(0, 700)")
            except Exception:
                break
            self.page.wait_for_timeout(1200)
        return None

    @_busy_guard
    def _click_close_detail(self) -> None:
        """转发结束后点一次关闭叉，把页面退回推荐流。

        实测坐标（1280×900 视口）：详情页左上角关闭叉 (105,123)。
        """
        try:
            self.page.wait_for_timeout(800)
            self.page.mouse.click(105, 123)
            self._log("share: 点了关闭叉 (105,123)，退回推荐流")
            self.page.wait_for_timeout(1200)
        except Exception as e:
            self._log("share: 点关闭叉失败 %s" % e)

    def back_to_feed(self) -> dict:
        """把页面退回推荐流：详情页/浮层就点关闭叉，已经在推荐流就不动。"""
        try:
            url = self.page.url or ""
            if ("/video/" in url) or ("modal_id=" in url):
                self._click_close_detail()
                url = self.page.url or ""
            if ("/video/" in url) or ("modal_id=" in url) or ("jingxuan" in url):
                self.goto_home()
                url = self.page.url or ""
            self._log("back_to_feed: 当前 url=%s" % url[:70])
            return {"ok": True, "url": url[:120]}
        except Exception as e:
            self._log("back_to_feed 失败: %s" % e)
            return {"ok": False, "error": str(e)}

    def share_comment(self, modal_id: str, target: str, author: str = "", text: str = "") -> dict:
        """原生分享某条评论：直开作品页 → 滚到那条评论 → 点「分享」→ 选人。

        结束时一定回推荐流首页：评论转发会把页面带到作品页，
        停在那儿的话下一次自主刷的 feed 会读到空列表（标题初筛一条都挑不出来）。
        """
        mid = str(modal_id or "")
        if not mid:
            raise RuntimeError("没有作品 id，不猜，跳过")
        try:
            self._open_video_page(mid)      # 直开 + 网址校验 + 播放器就绪等待
            self._settle_dm(target)         # 同样先把私信面板装好（保持开着）

            pos = self._find_comment_share_button(author, text)
            if not pos:
                raise RuntimeError("滚动一整屏都没找到那条评论的分享按钮（作者=%s）" % (author or "?"))

            self.page.mouse.click(pos["x"], pos["y"])
            self.page.wait_for_timeout(2500)

            body = self.page.evaluate("() => document.body.innerText")
            if "分享给朋友" not in body:
                raise RuntimeError("评论的分享面板没打开")

            res = self._share_panel_to(target)
            res.update({"target": target, "author": author, "text": (text or "")[:40], "modal_id": mid})
            self._log("share_comment: %s → %s" % (
                (author or "?")[:12], "成功" if res.get("ok") else "没发出去"))
            return res
        finally:
            try:
                self.back_to_feed()
            except Exception:
                pass
            try:
                self._close_extra_pages()
            except Exception:
                pass

    @_busy_guard
    def post_comment(self, modal_id: str, text: str) -> dict:
        """普通评论：复用当前作品页或按编号打开，输入后点发布，不在这里关页；发布后等输入框清空才确认成功，并非看到评论上墙。"""
        mid = str(modal_id or "").strip()
        text = str(text or "").strip()
        if not mid or not text:
            return {"ok": False, "error": "缺少作品编号或评论内容"}
        self._open_video_page(mid)
        self._open_note_comments()
        rule, pick_info = self._pick_reply_input(mid)
        if rule is None:
            return {"ok": False, "error": "没找到当前作品详情里的评论输入框", "pick": pick_info}
        rule.scroll_into_view_if_needed()
        box = rule.bounding_box()
        self.page.mouse.click(box["x"] + box["width"] * 0.4, box["y"] + box["height"] / 2)
        editor = rule.locator('[contenteditable="true"]').first
        editor.wait_for(state="visible")
        editor.click()
        self.page.keyboard.type(text)
        # 点发布前确认框里确实有内容，后面清空才是“有内容 → 空”
        try:
            before_text = (editor.inner_text(timeout=2000) or "").strip()
        except Exception:
            before_text = ""
        if not before_text:
            return {"ok": False, "error": "发布前没能确认评论输入框里有内容，未点击发布"}
        rule.locator(".wchsYBpK").last.click()
        # 有界轮询等待输入框清空：约每 0.25 秒读一次，最多约 5 秒
        cleared = False
        for _ in range(20):
            self.page.wait_for_timeout(250)
            try:
                if not (editor.inner_text(timeout=200) or "").strip():
                    cleared = True
                    break
            except Exception:
                # 重渲染时短暂读不到属正常，继续等到超时；读不到清空不算成功
                continue
        if not cleared:
            return {"ok": False, "error": "发布后评论输入框没有清空，无法确认评论已发出"}
        return {"ok": True}

    # 本地补丁(replydiag_20261231)：楼中楼“回复”环节现场诊断。只读页面状态、写截图和步骤记录，不改发送判断。
    _REPLY_DIAG_STATE_JS = r"""() => {
        const rect = (e) => {
            const r = e.getBoundingClientRect();
            return {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height), visible: r.width > 0 && r.height > 0};
        };
        const chain = (e) => {
            const out = [];
            let p = e;
            for (let i = 0; i < 14 && p; i++, p = p.parentElement) {
                const e2 = (p.getAttribute && p.getAttribute('data-e2e')) || '';
                const id = p.id || '';
                const c = (typeof p.className === 'string' ? p.className : '').trim();
                const r = p.getBoundingClientRect();
                out.push({tag: p.tagName, e2e: e2, id: id, cls: c.slice(0, 120), x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height)});
            }
            return out;
        };
        const covered = (e) => {
            const r = e.getBoundingClientRect();
            if (!(r.width > 0 && r.height > 0)) return null;
            try {
                const t = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
                return !!(t && (t === e || e.contains(t) || t.contains(e)));
            } catch (err) { return null; }
        };
        const inModal = (e) => {
            const m = document.querySelector('[data-e2e="modal-video-container"]');
            return !!(m && m.contains(e));
        };
        const ae = document.activeElement;
        const active = ae ? {tag: ae.tagName, cls: (typeof ae.className === 'string' ? ae.className : '').slice(0, 160), contenteditable: (ae.getAttribute && ae.getAttribute('contenteditable')) || '', text: (ae.innerText || '').slice(0, 300)} : null;
        const editors = [...document.querySelectorAll('[contenteditable="true"]')].map(e => Object.assign({cls: (typeof e.className === 'string' ? e.className : '').slice(0, 160), text: (e.innerText || '').slice(0, 300)}, rect(e)));
        const inputs = [...document.querySelectorAll('[class*="comment-input"]')].map(e => Object.assign({cls: (typeof e.className === 'string' ? e.className : '').slice(0, 160), text: (e.innerText || '').slice(0, 500), covered: covered(e), inModal: inModal(e), chain: chain(e)}, rect(e)));
        const hints = [];
        document.querySelectorAll('div,span,p').forEach(e => {
            if (e.children.length) return;
            const t = (e.innerText || '').trim();
            if (t && t.length < 120 && /回复\s*@|回复@/.test(t)) {
                const r = e.getBoundingClientRect();
                if (r.width > 0 && r.height > 0) hints.push(Object.assign({tag: e.tagName, cls: (typeof e.className === 'string' ? e.className : '').slice(0, 120), text: t.slice(0, 120)}, rect(e)));
            }
        });
        const noticePanel = document.querySelector('[data-e2e="listDlgTest-container"]');
        const imDialog = document.querySelector('[data-e2e="im-dialog"]');
        return {
            url: location.href,
            bodyLen: document.body ? (document.body.innerText || '').length : 0,
            modal: !!document.querySelector('[data-e2e="modal-video-container"]'),
            note: !!document.querySelector('[data-e2e="note-detail"]'),
            commentItems: document.querySelectorAll('[data-e2e="comment-item"]').length,
            noticePanelOpen: !!(noticePanel && (noticePanel.offsetParent || noticePanel.getClientRects().length)),
            imDialog: !!(imDialog && imDialog.getClientRects().length),
            active: active,
            editors: editors,
            inputs: inputs,
            hints: hints
        };
    }"""

    def _reply_diag_open(self, kind: str = "post") -> str:
        try:
            root = os.path.join(_BASE, "logs", "reply_diag")
            os.makedirs(root, exist_ok=True)
            d = os.path.join(root, "%s_%s_%s" % (time.strftime("%Y%m%d_%H%M%S"), kind, str(int(time.time() * 1000))[-4:]))
            os.makedirs(d, exist_ok=True)
            return d
        except Exception:
            return ""

    def _reply_diag(self, diag_dir: str, label: str, extra: dict | None = None, shot: bool = False) -> None:
        """落一步现场：页面状态文本 + 可选截图。任何异常都吞掉，不能拖垮回复本身。"""
        if not diag_dir:
            return
        rec = {"label": label, "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]}
        try:
            rec["state"] = self.page.evaluate(self._REPLY_DIAG_STATE_JS)
        except Exception as e:
            rec["state_error"] = "%s: %s" % (type(e).__name__, e)
        if extra:
            rec.update(extra)
        try:
            with open(os.path.join(diag_dir, "steps.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass
        if shot:
            try:
                self.page.screenshot(path=os.path.join(diag_dir, label + ".png"))
            except Exception as e:
                rec["shot_error"] = "%s: %s" % (type(e).__name__, e)
        try:
            st = rec.get("state") or {}
            act = st.get("active") or {}
            self._log("reply_diag[%s] url=%s modal=%s items=%s active=%s inputs=%d hints=%d 诊断目录=%s" % (
                label, str(st.get("url") or "")[:80], st.get("modal"), st.get("commentItems"),
                str(act.get("tag") or "?") + "/" + str(act.get("contenteditable") or "-"),
                len(st.get("inputs") or []), len(st.get("hints") or []), diag_dir))
        except Exception:
            pass

    def post_reply(self, modal_id: str, text: str, dry_run: bool = False, mention_name: str = "") -> dict:
        """回复楼里最底下那条可见评论：先点它自己的“回复”，再在底部输入框输入正文并发布。

        本地补丁(replydiag_20261231)：dry_run=True 只走到“输入框是否进入回复状态”为止，
        不输入正文、不点发布；每一步状态与失败截图写到 logs/reply_diag/。正常调用流程不变。
        本地补丁(mentionreply_20270102)：mention_name 非空时，在同一个楼中楼回复输入框里先键入 @昵称，
        点选同名候选并确认真实提及节点，再输入剩余正文；发布仍走本方法原有的楼中楼回复链。
        """
        mid = str(modal_id or "").strip()
        text = str(text or "").strip()
        mention_name = str(mention_name or "").strip()
        if not mid or (not mention_name and not text):
            return {"ok": False, "error": "缺少作品编号或回复内容"}
        diag_dir = self._reply_diag_open("dry" if dry_run else "post")
        entry_diag = {"mid": mid, "text_len": len(text), "dry_run": bool(dry_run)}
        if mention_name:
            entry_diag["mention_name"] = mention_name
        self._reply_diag(diag_dir, "00_entry", entry_diag)
        self._open_video_page(mid)
        self._reply_diag(diag_dir, "01_after_open_video_page")
        self._open_note_comments()
        self._reply_diag(diag_dir, "02_after_open_note_comments")
        target = self.page.evaluate_handle(r"""() => {
            const modal = document.querySelector('[data-e2e="modal-video-container"]');
            if (!modal) return null;
            const items = [...modal.querySelectorAll('[data-e2e="comment-item"]')];
            const top = items.find(el => !el.parentElement.closest('[data-e2e="comment-item"]'));
            if (!top) return null;
            const floor = [top, ...items.filter(el => el !== top && top.contains(el))];
            const vis = floor.filter(el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; });
            return vis.length ? vis[vis.length - 1] : null;
        }""")
        target_el = target.as_element()
        if target_el is None:
            self._reply_diag(diag_dir, "03_no_target", shot=True)
            return {"ok": False, "error": "没找到楼里可见的评论"}
        try:
            target_text = target_el.evaluate("e => (e.innerText || '').slice(0, 500)")
        except Exception as e:
            target_text = "<读取失败: %s: %s>" % (type(e).__name__, e)
        # 本地补丁(replyscroll_20270103)：按元素点击，让 Playwright 自己判断是否要滚动并确认按钮可点。
        reply_handle = target_el.evaluate_handle(r"""(el) => {
            const out = [];
            for (const e of el.querySelectorAll('*')) {
                const t = (e.innerText || '').trim();
                if (t !== '回复') continue;
                const r = e.getBoundingClientRect();
                if (r.width < 2 || r.height < 2) continue;
                const cs = getComputedStyle(e);
                if (cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0') continue;
                out.push({el: e, area: Math.round(r.width * r.height)});
            }
            out.sort((a, b) => a.area - b.area);
            return out.length ? out[0].el : null;
        }""")
        reply_el = reply_handle.as_element()
        if reply_el is None:
            self._reply_diag(diag_dir, "03_no_reply_button", {"target_text": target_text}, shot=True)
            return {"ok": False, "error": "最底下那条评论里没找到“回复”按钮"}
        click_info = {"target_text": target_text, "click_method": "element_auto_scroll"}
        self._reply_diag(diag_dir, "03_before_click", click_info)
        try:
            reply_el.click()
        except Exception as e:
            err = "%s: %s" % (type(e).__name__, e)
            self._reply_diag(diag_dir, "03_failed_click", {"target_text": target_text, "error": err}, shot=True)
            self._log("reply_diag: 点“回复”按钮失败 %s 诊断目录=%s" % (err, diag_dir))
            return {"ok": False, "error": "点“回复”按钮失败：" + err}
        self._reply_diag(diag_dir, "04_just_after_click", click_info)
        # 本地补丁(replydiag_20261231)：把 900ms 等待切成 9 个小步，每步只读页面状态，变了就记一笔，好看出点击后页面什么时候变。
        if diag_dir:
            prev_fp = None
            for _i in range(9):
                self.page.wait_for_timeout(100)
                try:
                    st = self.page.evaluate(self._REPLY_DIAG_STATE_JS)
                    act = st.get("active") or {}
                    fp = (str(st.get("url") or "")[:80], bool(st.get("modal")), bool(st.get("note")),
                          int(st.get("commentItems") or 0), bool(st.get("imDialog")),
                          str(act.get("tag") or "") + "/" + str(act.get("contenteditable") or "-"),
                          tuple((e.get("h") or 0, e.get("w") or 0, (e.get("text") or "")[:40]) for e in (st.get("editors") or [])),
                          tuple((e.get("visible"), (e.get("text") or "")[:60]) for e in (st.get("inputs") or [])),
                          len(st.get("hints") or []))
                    if fp != prev_fp:
                        prev_fp = fp
                        rec = {"label": "04_poll_%dms" % ((_i + 1) * 100), "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3], "state": st}
                        try:
                            with open(os.path.join(diag_dir, "steps.jsonl"), "a", encoding="utf-8") as f:
                                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                        except Exception:
                            pass
                        self._log("reply_diag[04_poll_%dms] url=%s modal=%s note=%s items=%s active=%s inputs=%d hints=%d" % (
                            (_i + 1) * 100, str(st.get("url") or "")[:80], st.get("modal"), st.get("note"),
                            st.get("commentItems"), str(act.get("tag") or "?") + "/" + str(act.get("contenteditable") or "-"),
                            len(st.get("inputs") or []), len(st.get("hints") or [])))
                except Exception as e:
                    self._log("reply_diag[04_poll_%dms] 读取失败 %s: %s" % ((_i + 1) * 100, type(e).__name__, e))
        else:
            self.page.wait_for_timeout(900)
        self._reply_diag(diag_dir, "05_after_wait_900ms")
        rule, pick_info = self._pick_reply_input(mid)
        self._reply_diag(diag_dir, "05b_after_pick_reply_input", {"pick": pick_info})
        self._log("reply_diag[05b_after_pick_reply_input] ok=%s scope=%s inModal=%s reason=%s rect=%s 诊断目录=%s" % (
            pick_info.get("ok"), pick_info.get("scope"), pick_info.get("inModal"),
            str(pick_info.get("reason") or "")[:160], pick_info.get("rect"), diag_dir))
        if rule is None:
            self._reply_diag(diag_dir, "05c_failed_no_reply_input", {"pick": pick_info}, shot=True)
            self._log("reply_diag: 失败=没找到当前作品详情里的评论输入框 诊断目录=%s reason=%s" % (
                diag_dir, str(pick_info.get("reason") or "")[:160]))
            return {"ok": False, "error": "没找到当前作品详情里的评论输入框", "diag_dir": diag_dir, "pick": pick_info}
        try:
            rule_count = rule.count()
        except Exception as e:
            rule_count = -1
        rule_err = ""
        try:
            rule_text = (rule.inner_text(timeout=2000) or "")
        except Exception as e:
            rule_text = ""
            rule_err = "%s: %s" % (type(e).__name__, e)
        read_info = {"rule_count": rule_count, "rule_text": rule_text[:500], "rule_read_error": rule_err, "pick": pick_info}
        self._reply_diag(diag_dir, "06_after_rule_text", read_info)
        if "回复@" not in rule_text:
            read_info["error"] = "点击回复后输入框没有进入回复状态"
            self._reply_diag(diag_dir, "07_failed_not_reply_state", read_info, shot=True)
            self._log("reply_diag: 失败=点击后没读到“回复@” 诊断目录=%s rule_count=%s rule_text=%r rule_err=%s" % (diag_dir, rule_count, rule_text[:100], rule_err))
            return {"ok": False, "error": "点击回复后输入框没有进入回复状态"}
        if dry_run:
            self._reply_diag(diag_dir, "08_dry_ok_reply_state", {"rule_text": rule_text[:500], "pick": pick_info}, shot=True)
            self._log("reply_diag: 干跑已进入回复状态（没打字、没发布）诊断目录=%s" % diag_dir)
            return {"ok": True, "dry_run": True, "rule_text": rule_text[:200], "diag_dir": diag_dir, "pick": pick_info}
        editor = rule.locator('[contenteditable="true"]').first
        editor.wait_for(state="visible")
        focused = self.page.evaluate("() => { const ae = document.activeElement; return !!(ae && ae.getAttribute && ae.getAttribute('contenteditable') === 'true'); }")
        if not focused:
            editor.click()
        self._reply_diag(diag_dir, "08_before_type", {"reply_len": len(text)})
        if not mention_name:
            self.page.keyboard.type(text)
        else:
            # 本地补丁(mentionreply_20270102)：真实 @ 提及。先键入 @昵称 唤出候选；
            # 只在本次已锁定（带 data-dy-reply-target="1"）的回复输入容器内点选文字严格等于昵称的可见候选。
            typed_at = "@" + mention_name.lower()
            self._reply_diag(diag_dir, "08_mention_type_prefix", {"typed": typed_at})
            self.page.keyboard.type(typed_at)
            at_panel = rule.locator('[class*="atBox-inner-container"]')
            at_item = at_panel.get_by_text(mention_name, exact=True).filter(visible=True)
            try:
                at_item.first.wait_for(state="visible", timeout=6000)
            except Exception:
                self._reply_diag(diag_dir, "08_mention_no_candidate", {"mention_name": mention_name}, shot=True)
                return {"ok": False, "error": "输入@%s后没在回复输入框里看到名字完全一致的@候选，未输入正文，也未发布" % mention_name}
            try:
                at_item.first.click(timeout=5000)
            except Exception as e:
                self._reply_diag(diag_dir, "08_mention_click_error", {"error": "%s: %s" % (type(e).__name__, e)}, shot=True)
                return {"ok": False, "error": "点选@%s候选失败，未输入正文，也未发布" % mention_name}
            # 点击后必须出现真实的提及节点，且文本就是 @昵称（页面上显示的写法）。
            mention_word = editor.locator(".douyin_mention_word").filter(visible=True)
            try:
                mention_word.first.wait_for(state="visible", timeout=5000)
            except Exception:
                self._reply_diag(diag_dir, "08_mention_node_missing", {"mention_name": mention_name}, shot=True)
                return {"ok": False, "error": "点选@%s候选后回复输入框里没有出现真实的@提及对象，未输入正文，也未发布" % mention_name}
            try:
                mention_count = mention_word.count()
                mention_texts = [(mention_word.nth(i).inner_text(timeout=1000) or "").strip() for i in range(mention_count)]
            except Exception as e:
                self._reply_diag(diag_dir, "08_mention_node_read_error", {"error": "%s: %s" % (type(e).__name__, e)}, shot=True)
                return {"ok": False, "error": "没能读到@%s的提及对象，未输入正文，也未发布" % mention_name}
            want_mention_text = "@" + mention_name
            if mention_count != 1 or mention_texts[0] != want_mention_text:
                self._reply_diag(diag_dir, "08_mention_node_mismatch", {"mention_texts": mention_texts, "expected": want_mention_text}, shot=True)
                return {"ok": False, "error": "选中的@提及对象不是“%s”，未输入正文，也未发布" % want_mention_text}
            # 选完后候选面板应消失；若仍可见，则必须确认它已不再覆盖编辑框。
            panel_gone = False
            try:
                rule.locator('[class*="atBox-inner-container"]').filter(visible=True).first.wait_for(state="hidden", timeout=3000)
                panel_gone = True
            except Exception:
                panel_gone = False
            if not panel_gone:
                try:
                    eb = editor.bounding_box()
                    remaining = rule.locator('[class*="atBox-inner-container"]').filter(visible=True)
                    covering = False
                    for i in range(remaining.count()):
                        pb = remaining.nth(i).bounding_box()
                        if not pb or not eb:
                            continue
                        if (pb["x"] < eb["x"] + eb["width"] and pb["x"] + pb["width"] > eb["x"]
                                and pb["y"] < eb["y"] + eb["height"] and pb["y"] + pb["height"] > eb["y"]):
                            covering = True
                            break
                    if covering or not eb:
                        self._reply_diag(diag_dir, "08_mention_panel_still_open", {"mention_name": mention_name}, shot=True)
                        return {"ok": False, "error": "点选@%s后候选面板还没有关闭并仍遮住回复输入框，未输入正文，也未发布" % mention_name}
                except Exception as e:
                    self._reply_diag(diag_dir, "08_mention_panel_check_error", {"error": "%s: %s" % (type(e).__name__, e)}, shot=True)
                    return {"ok": False, "error": "点选@%s后没法确认候选面板已关闭，未输入正文，也未发布" % mention_name}
            self._reply_diag(diag_dir, "08_mention_selected", {"mention_text": mention_texts[0], "panel_gone": panel_gone})
            # 确认选中后才输入剩余正文；真实提及自带尾随空格，这里不额外补空格。
            self.page.keyboard.type(text)
        try:
            before_text = (editor.inner_text(timeout=2000) or "").strip()
        except Exception:
            before_text = ""
        if not before_text:
            self._reply_diag(diag_dir, "09_failed_no_text_before_post", {"before_text": before_text[:100]}, shot=True)
            return {"ok": False, "error": "发布前没能确认回复输入框里有内容，未点击发布"}
        if mention_name:
            # 本地补丁(mentionreply_20270102)：发送前核对整段内容 = @昵称 + 空格 + 剩余正文（空正文时只有 @昵称）。
            expected_text = ("@" + mention_name + " " + text).strip()
            if before_text != expected_text:
                self._reply_diag(diag_dir, "09_failed_mention_text_mismatch", {"before_text": before_text[:200], "expected_text": expected_text[:200]}, shot=True)
                return {"ok": False, "error": "发布前发现回复输入框里的内容和预期的@提及加正文不一致，未点击发布"}
        try:
            rule.locator(".wchsYBpK").last.click()
        except Exception as e:
            self._reply_diag(diag_dir, "09_failed_click_post", {"error": str(e)}, shot=True)
            return {"ok": False, "error": "点发布按钮失败：%s" % e}
        cleared = False
        for _ in range(20):
            self.page.wait_for_timeout(250)
            try:
                if not (editor.inner_text(timeout=200) or "").strip():
                    cleared = True
                    break
            except Exception:
                continue
        if not cleared:
            self._reply_diag(diag_dir, "09_failed_not_cleared", {"reply_len": len(text)}, shot=True)
            return {"ok": False, "error": "发布后回复输入框没有清空，无法确认回复已发出"}
        self._reply_diag(diag_dir, "10_ok", {"reply_len": len(text)})
        return {"ok": True}

    # 本地补丁(replydiag_20261231)：现场诊断探针——打开通知点一次“回复”，只读输入框状态；不打字、不发布。
    def reply_diag_probe(self, nid_str: str = "", modal_id: str = "") -> dict:
        out = {"ok": False, "tag": "reply_diag"}
        nid = str(nid_str or "").strip()
        mid = str(modal_id or "").strip()
        try:
            if nid:
                opened = self.notice_open(nid)
                out["notice_open"] = {
                    "ok": opened.get("ok"),
                    "reason": opened.get("reason"),
                    "url": str(opened.get("url") or "")[:160],
                    "comment_open": opened.get("comment_open"),
                    "row": str((opened.get("row") or {}).get("text") or "")[:80],
                }
                if not opened.get("ok"):
                    out["error"] = "打开通知失败"
                    return out
            if not mid:
                m = re.search(r"modal_id=(\d+)", self.page.url or "")
                mid = m.group(1) if m else ""
            out["modal_id"] = mid
            if not mid:
                out["error"] = "没有作品编号（url 里无 modal_id）"
                return out
            try:
                floor = self.read_floor()
                items = floor.get("items") or []
                last_lines = []
                if items:
                    last_lines = [str(s)[:120] for s in ((items[-1] or {}).get("lines") or [])[:8]]
                out["floor"] = {"ok": floor.get("ok"), "reason": floor.get("reason"), "n_items": len(items), "last_lines": last_lines}
            except Exception as e:
                out["floor_error"] = str(e)
            res = self.post_reply(mid, "reply_diag_dry_run", dry_run=True)
            out["result"] = res
            out["diag_dir"] = res.get("diag_dir", "")
            out["ok"] = bool(res.get("ok") and res.get("dry_run"))
            out["error"] = res.get("error", "")
            return out
        except Exception as e:
            out["error"] = "%s: %s" % (type(e).__name__, e)
            return out
        finally:
            try:
                self.page.keyboard.press("Escape")
            except Exception:
                pass
            try:
                self.close_detail()
            except Exception:
                pass

    def reply_button_probe(self, modal_id: str = "", nid_str: str = "", draft: str = "探针草稿", tag: str = "probe") -> dict:
        """只填草稿不发布的探针：点开一栋楼，点最底下那条评论自己的“回复”，看输入框变化，打草稿后清空。"""
        import os as _os
        out = {"ok": False, "tag": tag}
        shot_dir = r"C:\Users\啊\Documents\deepseek-harness\工作区\(3)astrbot运维组\.research\comment_notice_listen_20261230"
        editor = None
        try:
            if nid_str:
                opened = self.notice_open(nid_str)
                out["notice_open"] = opened
                if not opened.get("ok"):
                    return out
            elif modal_id:
                self.page.goto("https://www.douyin.com/?modal_id=%s&recommend=1" % modal_id, wait_until="domcontentloaded", timeout=60000)
                self.page.wait_for_timeout(3500)
                out["debug_after_goto"] = self.page.evaluate("() => ({url: location.href, modal: !!document.querySelector('[data-e2e=\"modal-video-container\"]'), items: document.querySelectorAll('[data-e2e=\"comment-item\"]').length, bodyLen: (document.body.innerText || '').length})")
                try:
                    n_items = self.page.evaluate("() => document.querySelectorAll('[data-e2e=\"comment-item\"]').length")
                    if not n_items:
                        icons = self.page.evaluate("""() => [...document.querySelectorAll('[data-e2e="feed-comment-icon"]')].map(e => { const r = e.getBoundingClientRect(); return {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height), vis: r.width > 0 && r.height > 0 && r.x >= 0 && r.y >= 0 && r.x < innerWidth && r.y < innerHeight}; }).filter(o => o.vis)""")
                        out["comment_icons"] = icons
                        if icons:
                            icons.sort(key=lambda o: -(o["w"] * o["h"]))
                            ic = icons[0]
                            self.page.mouse.click(ic["x"] + ic["w"] / 2.0, ic["y"] + ic["h"] / 2.0)
                            self.page.wait_for_timeout(2500)
                    out["debug_after_click_icon"] = self.page.evaluate("() => ({url: location.href, modal: !!document.querySelector('[data-e2e=\"modal-video-container\"]'), items: document.querySelectorAll('[data-e2e=\"comment-item\"]').length, bodyLen: (document.body.innerText || '').length})")
                except Exception as e:
                    out["debug_click_error"] = str(e)
                try:
                    self.page.screenshot(path=_os.path.join(shot_dir, "reply_probe_%s_after_goto.png" % tag))
                except Exception:
                    pass
            out["url_before"] = (self.page.url or "")[:160]
            target = self.page.evaluate_handle(r"""() => {
                const modal = document.querySelector('[data-e2e="modal-video-container"]');
                if (!modal) return null;
                const items = [...modal.querySelectorAll('[data-e2e="comment-item"]')];
                const top = items.find(el => !el.parentElement.closest('[data-e2e="comment-item"]'));
                if (!top) return null;
                const floor = [top, ...items.filter(el => el !== top && top.contains(el))];
                const vis = floor.filter(el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; });
                return vis.length ? vis[vis.length - 1] : null;
            }""")
            target_el = target.as_element()
            if target_el is None:
                out["error"] = "没找到楼里可见的评论"
                return out
            try:
                top_handle = self.page.evaluate_handle(r"""() => {
                    const modal = document.querySelector('[data-e2e="modal-video-container"]');
                    if (!modal) return null;
                    const items = [...modal.querySelectorAll('[data-e2e="comment-item"]')];
                    return items.find(el => !el.parentElement.closest('[data-e2e="comment-item"]')) || null;
                }""")
                top_el = top_handle.as_element()
                if top_el is not None:
                    cnt = top_el.evaluate(r"""(top) => { const items = [...top.querySelectorAll('[data-e2e="comment-item"]')]; return items.filter(el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; }).length; }""")
                    out["floor_visible_count_before_expand"] = cnt
                    if cnt <= 1:
                        exp = top_el.evaluate_handle(r"""(top) => {
                            for (const e of top.querySelectorAll('span,div')) {
                                const t = (e.innerText || '').trim();
                                if (!/^展开\s*\d+\s*条回复$/.test(t)) continue;
                                const r = e.getBoundingClientRect();
                                if (r.width < 2 || r.height < 2) continue;
                                const cs = getComputedStyle(e);
                                if (cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0') continue;
                                return e;
                            }
                            return null;
                        }""")
                        exp_el = exp.as_element()
                        if exp_el is not None:
                            box = exp_el.bounding_box()
                            if box:
                                out["expand_clicked"] = {"x": round(box["x"]), "y": round(box["y"]), "w": round(box["width"]), "h": round(box["height"])}
                                self.page.mouse.click(box["x"] + box["width"] / 2.0, box["y"] + box["height"] / 2.0)
                                self.page.wait_for_timeout(1800)
                                target = top_el.evaluate_handle(r"""(top) => { const items = [...top.querySelectorAll('[data-e2e="comment-item"]')]; const vis = items.filter(el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; }); return vis.length ? vis[vis.length - 1] : null; }""")
                                target_el = target.as_element()
                                if target_el is None:
                                    out["error"] = "展开回复后没找到楼里可见的评论"
                                    return out
            except Exception as e:
                out["expand_error"] = str(e)
            out["target_text"] = target_el.evaluate("e => (e.innerText || '').slice(0, 300)")
            cands = target_el.evaluate(r"""(el) => {
                const out = [];
                for (const e of el.querySelectorAll('*')) {
                    const t = (e.innerText || '').trim();
                    if (t !== '回复') continue;
                    const r = e.getBoundingClientRect();
                    if (r.width < 2 || r.height < 2) continue;
                    const cs = getComputedStyle(e);
                    if (cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0') continue;
                    out.push({tag: e.tagName, cls: (typeof e.className === 'string' ? e.className : '').slice(0, 120), x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height), area: Math.round(r.width * r.height), childCount: e.children.length});
                }
                out.sort((a, b) => a.area - b.area);
                return out;
            }""")
            out["reply_candidates"] = cands
            if not cands:
                out["error"] = "最底下那条评论里没找到“回复”按钮"
                return out
            c = cands[0]
            out["clicked"] = c
            self.page.mouse.click(c["x"] + c["w"] / 2.0, c["y"] + c["h"] / 2.0)
            self.page.wait_for_timeout(900)
            out["url_after_click"] = (self.page.url or "")[:160]
            state_js = r"""() => {
                const ae = document.activeElement;
                const info = ae ? {tag: ae.tagName, cls: (typeof ae.className === 'string' ? ae.className : '').slice(0, 120), contenteditable: ae.getAttribute('contenteditable'), text: (ae.innerText || '').slice(0, 200), placeholder: ae.getAttribute('data-placeholder') || ae.getAttribute('placeholder') || ''} : null;
                const eds = [...document.querySelectorAll('[contenteditable="true"]')].map(e => { const r = e.getBoundingClientRect(); return {cls: (typeof e.className === 'string' ? e.className : '').slice(0, 120), x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height), text: (e.innerText || '').slice(0, 200), visible: r.width > 0 && r.height > 0}; });
                const inputs = [...document.querySelectorAll('[class*="comment-input"]')].map(e => { const r = e.getBoundingClientRect(); return {cls: (typeof e.className === 'string' ? e.className : '').slice(0, 120), x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height), text: (e.innerText || '').slice(0, 200), visible: r.width > 0 && r.height > 0}; });
                const hints = [];
                document.querySelectorAll('div,span,p').forEach(e => { if (e.children.length) return; const t = (e.innerText || '').trim(); if (t && t.length < 80 && /回复\s*@|回复@|回复\s*Q/.test(t)) { const r = e.getBoundingClientRect(); if (r.width > 0 && r.height > 0) hints.push({tag: e.tagName, cls: (typeof e.className === 'string' ? e.className : '').slice(0, 100), text: t, x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height)}); } });
                return {url: location.href, active: info, editors: eds, inputs: inputs, hints: hints};
            }"""
            out["after_click"] = self.page.evaluate(state_js)
            try:
                self.page.screenshot(path=_os.path.join(shot_dir, "reply_probe_%s_after_click.png" % tag))
                out["screenshot_after_click"] = "saved"
            except Exception as e:
                out["screenshot_error"] = str(e)
            ed_handle = self.page.evaluate_handle(r"""() => {
                const ae = document.activeElement;
                if (ae && ae.getAttribute && ae.getAttribute('contenteditable') === 'true') return ae;
                const eds = [...document.querySelectorAll('[contenteditable="true"]')].filter(e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; });
                eds.sort((a, b) => { const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect(); return ra.width * ra.height - rb.width * rb.height; });
                return eds.length ? eds[0] : null;
            }""")
            editor = ed_handle.as_element()
            if editor is None:
                out["error"] = "点击回复后没找到可编辑的输入框"
                return out
            out["editor_before"] = editor.evaluate("e => (e.innerText || '')")
            focused = self.page.evaluate("() => { const ae = document.activeElement; return !!(ae && ae.getAttribute && ae.getAttribute('contenteditable') === 'true'); }")
            if not focused:
                box = editor.bounding_box()
                if box:
                    self.page.mouse.click(box["x"] + box["width"] / 2.0, box["y"] + box["height"] / 2.0)
                    self.page.wait_for_timeout(300)
            self.page.keyboard.type(draft)
            self.page.wait_for_timeout(600)
            out["editor_after_type"] = editor.evaluate("e => (e.innerText || '')")
            out["after_type"] = self.page.evaluate(state_js)
            try:
                self.page.screenshot(path=_os.path.join(shot_dir, "reply_probe_%s_after_type.png" % tag))
                out["screenshot_after_type"] = "saved"
            except Exception as e:
                out["screenshot_error2"] = str(e)
            self.page.keyboard.press("Control+A")
            self.page.keyboard.press("Backspace")
            self.page.wait_for_timeout(400)
            out["editor_after_clear"] = editor.evaluate("e => (e.innerText || '')")
            if (out["editor_after_clear"] or "").strip():
                self.page.keyboard.press("Delete")
                self.page.wait_for_timeout(300)
                out["editor_after_clear2"] = editor.evaluate("e => (e.innerText || '')")
            out["ok"] = not (out.get("editor_after_clear") or "").strip() and not (out.get("editor_after_clear2") or "").strip()
            return out
        except Exception as e:
            out["error"] = "%s: %s" % (type(e).__name__, e)
            return out
        finally:
            try:
                if editor is not None:
                    txt = editor.evaluate("e => (e.innerText || '')")
                    if (txt or "").strip():
                        editor.click()
                        self.page.keyboard.press("Control+A")
                        self.page.keyboard.press("Backspace")
                        self.page.wait_for_timeout(300)
            except Exception:
                pass
            try:
                self.page.keyboard.press("Escape")
            except Exception:
                pass
            try:
                self.close_detail()
            except Exception:
                pass

    def _close_extra_pages(self) -> None:
        """把主页面之外多出来的标签全关掉（比如点出来一直挂着的作者主页）。"""
        try:
            pages = list(self.ctx.pages)
        except Exception:
            return
        closed = 0
        for p in pages:
            if p is self.page:
                continue
            try:
                p.close()
                closed += 1
            except Exception:
                pass
        if closed:
            self._log("pages: 关掉 %d 个多余标签" % closed)

    def _log_pages(self, tag: str) -> None:
        """把当前所有标签页的地址记一行，用来定位多出来的页面是谁开的。"""
        try:
            urls = [((p.url or "")[:70]) for p in self.ctx.pages]
        except Exception:
            urls = []
        self._log("pages[%s]: %d 个 %s" % (tag, len(urls), urls))

    @_busy_guard
    def _digg_liked(self) -> bool:
        """当前作品是不是已经点过赞（避免按 z 又把它取消掉）。"""
        try:
            return bool(self.page.evaluate(r"""() => {
                const el = document.querySelector('[data-e2e="video-player-digg"]');
                if (!el) return false;
                const cls = (el.className || '').toString();
                if (/liked|isLiked|active|selected/i.test(cls)) return true;
                const txt = (el.getAttribute('aria-label') || '') + (el.getAttribute('title') || '');
                if (/取消|已赞|已点赞/.test(txt)) return true;
                return false;
            }"""))
        except Exception:
            return False

    def share(self, target: str, title: str = "", modal_id: str = "", like: bool = True) -> dict:
        """把视频原生转发给某个朋友（分享 → 发送给朋友 → 选人 → 分享）。

        有 modal_id 就按 id 直开，没有才回退到按标题找推荐流里的卡片。
        """
        mid = str(modal_id or "")
        touched = False
        try:
            if mid:
                # 照「抖音AI陪看」那条路：选中就按 id 直开作品页，
                # 不在推荐流里回头找——回头找永远对不上，还会闪。
                touched = True
                self._open_video_page(mid, require_bar=True)
                self._log_pages("打开详情页后")
            else:
                # 没 id 就明说，不再回推荐流按标题找卡片——那一步就是点歪的根源
                raise RuntimeError("这条没拿到作品 id，不按标题瞎点，跳过")
            try:
                self.page.locator("text=我知道了").first.click(timeout=2500)
                self.page.wait_for_timeout(600)
            except Exception:
                pass

            self._settle_dm(target)   # 先把私信面板装好（保持开着），避免转发中途弹出来

            self._log("share: 弹窗已打开 url=%s%s" % (
                (self.page.url or "")[:90], "" if mid else "（走的是按标题找卡片）"))

            # 记录弹窗实际内容，用于回报
            info = self.page.evaluate(r"""() => {
            const lines = document.body.innerText.split('\n').map(s => s.trim()).filter(Boolean);
            const author = (lines.find(s => s.startsWith('@')) || '').slice(0, 40);
            let desc = '';
            for (const s of lines) {
                if (s.length > desc.length && s.length < 200 && !/^\d{1,2}:\d{2}$/.test(s)) desc = s;
            }
            return {author: author, desc: desc.slice(0, 80)};
        }""")
            self._modal_info = info

            # 1.5 顺手点赞：先把焦点从输入框挪开，再按 z
            liked = False
            if not like:
                self._log("share: 这次不点赞（开关关闭或额度用完）")
            elif self._digg_liked():
                self._log("share: 这条已经点过赞了，不再按 z（避免取消）")
            else:
                try:
                    focus = self.page.evaluate(r"""() => {
                    const a = document.activeElement;
                    const info = a ? (a.tagName + '|' + (a.getAttribute('placeholder') || '') + '|' + (a.type || '')) : '';
                    if (a && a.blur) a.blur();
                    return info;
                }""")
                    self._log("share: 点赞前焦点=%s" % (focus or "无"))
                    self.page.wait_for_timeout(300)
                    # 点一下播放器把焦点落到页面上（输入框被 blur 后仍可能残留）
                    self.page.mouse.click(520, 450)
                    self.page.wait_for_timeout(300)
                    self.page.keyboard.press("z")
                    self.page.wait_for_timeout(900)
                    liked = True
                    self._log("share: 按 z 点赞")
                except Exception as e:
                    self._log("share: 点赞失败: %s" % e)

            # 2. 打开分享面板：data-e2e 定位 + 唯一匹配，不用固定坐标
            if not self._open_share_panel():
                try:
                    self.page.keyboard.press("Escape")
                    self.page.wait_for_timeout(800)
                except Exception:
                    pass
                raise RuntimeError("分享面板没打开")
            self._log_pages("分享面板打开后")

            # 3. 找联系人那一行，点它行内的发送按钮；唯一匹配才点
            clicked = False
            try:
                row = self.page.locator(
                    '[data-e2e="share-friend-item"], [data-e2e="share-panel-friend"], [data-e2e="share-user-item"]'
                ).filter(has_text=target)
                if row.count() == 1:
                    send = row.locator('[data-e2e="share-friend-send"], [data-e2e="share-group-send"]')
                    if send.count() == 1:
                        send.first.click()
                        clicked = True
                        self._log("share: 点中「%s」的发送按钮（data-e2e，唯一匹配）" % target)
                    else:
                        self._log("share: 「%s」那行里发送按钮匹配到 %d 个，不点" % (target, send.count()))
                else:
                    self._log("share: 「%s」匹配到 %d 行，不点" % (target, row.count()))
            except Exception as e:
                self._log("share: data-e2e 找好友出错 %s" % e)

            if not clicked:
                self._dump_share_panel("before-fallback")
                row = self.page.evaluate(r"""(target) => {
            const rows = [];
            document.querySelectorAll('div').forEach(el => {
                const t = (el.innerText || '').trim();
                if (!t || t.length > 60) return;
                if (!t.includes('分享')) return;
                const r = el.getBoundingClientRect();
                if (r.width < 200 || r.width > 400) return;
                if (!el.querySelector('div,span,button')) return;
                rows.push({text: t.replace(/\n/g, ' | '), x: r.x, y: r.y, w: r.width, h: r.height});
            });
            const hit = rows.find(r => r.text.startsWith(target));
            if (!hit) return null;
            return {x: hit.x + hit.w - 30, y: hit.y + hit.h / 2, text: hit.text};
            }""", target)

                if not row:
                    self._dump_share_panel("fallback-miss")
                    raise RuntimeError("分享列表里没有「%s」，不点" % target)

                self._log("share: 走文本兜底，点「%s」这一行" % target)
                self.page.mouse.click(row["x"], row["y"])
                self.page.wait_for_timeout(2500)

            # 三态判定，照人家的 not-sent / unknown 来
            body = self.page.evaluate("() => document.body.innerText")
            row_still = self.page.evaluate(r"""(t) => {
            const rows = Array.from(document.querySelectorAll('div')).filter(el => {
                const x = (el.innerText || '').trim();
                const r = el.getBoundingClientRect();
                return r.width > 200 && r.width < 400 && x.startsWith(t) && x.includes('分享');
            });
            return rows.length > 0;
        }""", target)
            if ("分享成功" in body) or ("捎句话" in body):
                sent = True
            elif row_still:
                sent = False        # 那一行还在、也没成功提示：确定没发出去
            else:
                sent = None         # 面板状态看不清：算未知，别重试
            self._log("share: 点给「%s」→ %s（点赞 %s）" % (
                target, {True: "成功", False: "没发出去(not-sent)", None: "状态未知"}[sent],
                "是" if liked else "否"))
            if sent is not True:
                self._dump_share_panel("result-%s" % ("not-sent" if sent is False else "unknown"))
            return {"ok": sent is True, "sent": sent, "target": target, "row": target, "liked": liked,
                    "wanted": title or mid,
                    "modal_id": mid,
                    "shared_author": (self._modal_info or {}).get("author", ""),
                    "shared_desc": ""}

        finally:
            if touched:
                try:
                    self.back_to_feed()
                except Exception:
                    pass
                try:
                    self._close_extra_pages()
                except Exception:
                    pass

    # ---------- 私信 ----------

    def open_message_panel(self) -> bool:
        """点右上角消息图标打开浮层；已在则直接返回。"""
        if self._is_busy() and not getattr(self, "_force_dm", False) and not self._dm_allowed_while_lease():
            log("忙（刷视频/转发中），先不开私信面板")
            return False
        if self._panel_open():
            return True
        # 首次调用时页面还是 about:blank，先回到抖音首页
        if "douyin.com" not in (self.page.url or ""):
            self.goto_home()
        # 实测：点击坐标 (1158, 28) 最可靠；页面刚加载时可能点空，重试两次
        for attempt in range(3):
            try:
                self.page.mouse.click(1158, 28)
            except Exception:
                pass
            deadline = time.time() + 6
            while time.time() < deadline:
                self.page.wait_for_timeout(600)
                if self._panel_open():
                    return True
        try:
            self.page.locator(MSG_ENTRY).first.click(timeout=5000)
            self.page.wait_for_timeout(3000)
            if self._panel_open():
                return True
        except Exception:
            pass
        log("私信面板未出现")
        return False

    def _panel_open(self) -> bool:
        try:
            return bool(self.page.evaluate(
                "() => { const d=document.querySelector('[data-e2e=\"im-dialog\"]');"
                " return !!(d && (d.offsetParent || d.getClientRects().length)); }"
            ))
        except Exception:
            return False

    CONV_JS = r"""() => {
        const panel = document.querySelector('[data-e2e="im-dialog"]');
        // 只认带 data-e2e="conversation-item" 的会话行。
        // 原来有一段"按结构猜"的兜底：高 40~120、含头像图、2~5 行文本。
        // 结果在聊天视图下把消息卡片也当成会话行，dm_open 据此点下去会把卡片点开。
        // 读不到就返回空列表，宁可明确失败也不乱点。
        let items = Array.from(document.querySelectorAll('[data-e2e="conversation-item"]'));
        if (!items.length) return [];
        // 本地补丁(peerid_20261213)：会话行还带 React fiber 里的会话 id 和对方 sec_uid，
        // 用来按 uid 精确匹配（昵称改名/重名时仍然找得到正确的行）。
        const fiberFind = (el, want) => {
            let cur = el;
            for (let hop = 0; hop <= 3 && cur; hop += 1, cur = cur.parentElement) {
                let ks = [];
                try { ks = Object.keys(cur); } catch (e) { ks = []; }
                for (const k of ks) {
                    if (k.indexOf('__reactFiber$') !== 0 && k.indexOf('__reactInternalInstance$') !== 0) continue;
                    let f = cur[k];
                    for (let d = 0; d <= 3 && f; d += 1, f = f.return) {
                        const mp = f.memoizedProps;
                        if (!mp) continue;
                        if (want === 'conv' && mp.virtualItem && mp.virtualItem.id) return String(mp.virtualItem.id);
                        if (want === 'sec' && mp.conversation && mp.conversation.toParticipantSecUserId) {
                            return String(mp.conversation.toParticipantSecUserId);
                        }
                    }
                }
            }
            return '';
        };
        return items.map(el => {
            const r = el.getBoundingClientRect();
            const lines = (el.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
            return {name: lines[0] || "", preview: lines.slice(1, 3).join(' / ').slice(0, 100),
                    x: r.x + r.width / 2, y: r.y + r.height / 2,
                    w: Math.round(r.width), h: Math.round(r.height),
                    conv_id: fiberFind(el, 'conv'), peer_sec: fiberFind(el, 'sec')};
        }).filter(x => x.name && x.w > 100);
    }"""

    def _plugin_cfg(self) -> dict:
        """读插件配置：桥是独立进程，拿不到 AstrBot 的 config 对象。"""
        # 本地补丁(cfgpath_20261213)：配置在 core/data/config/<插件目录名>_config.json。
        # live 与打包版目录层级不同，往上找到 plugins 那一层再推，别写死层数。
        try:
            cur = os.path.dirname(os.path.abspath(__file__))
            for _ in range(8):
                parent = os.path.dirname(cur)
                if os.path.basename(parent) == "plugins":
                    data_dir = os.path.dirname(parent)
                    name = os.path.basename(cur)
                    path = os.path.join(data_dir, "config", name + "_config.json")
                    with open(path, encoding="utf-8-sig") as f:
                        return json.load(f) or {}
                    break
                cur = parent
        except Exception:
            pass
        return {}

    PEER_INDEX_JS = r"""() => {
        const out = {by_unique: {}, by_uid: {}};
        try {
            const st = window.userInfoStore && window.userInfoStore.usersInfoMap;
            const map = st && (st.data_ || st);
            if (map && typeof map.forEach === 'function') {
                map.forEach((v, k) => {
                    const val = (v && (v.value_ || v)) || {};
                    const rec = {uid: String(val.uid || k || ''),
                                 uniq: String(val.unique_id || ''),
                                 nick: String(val.nickname || ''),
                                 sec: String(val.sec_uid || '')};
                    if (rec.uid) out.by_uid[rec.uid] = rec;
                    if (rec.uniq) out.by_unique[rec.uniq.toLowerCase()] = rec;
                });
            }
        } catch (e) {}
        return out;
    }"""

    def _resolve_target_uid(self, name: str = "") -> dict:
        """主人标识（面板里的抖音号 / 数字 uid）→ {uid, sec, nick}；名字只做兜底。"""
        cfg = self._plugin_cfg()
        target = str(cfg.get("douyin_user_id") or "").strip()
        peer_name = str(name or os.environ.get("BRIDGE_PEER", "") or "").strip()
        # 只有请求的就是配置里那个目标（分享对象/主人）时才用它的 uid，
        # 否则按传入名字查，免得把别人的会话也打开成主人那条。
        cfg_name = str(cfg.get("share_target_name") or os.environ.get("BRIDGE_PEER", "") or "").strip()
        use_cfg_id = bool(target) and (not peer_name or peer_name == cfg_name or peer_name == target)
        try:
            idx = self.page.evaluate(self.PEER_INDEX_JS) or {}
        except Exception:
            return {}
        by_uid = idx.get("by_uid") or {}
        by_unique = idx.get("by_unique") or {}
        if use_cfg_id:
            hit = by_unique.get(target.lower()) or by_uid.get(target)
            if hit:
                hit = dict(hit)
                hit["src"] = "cfg"
                return hit
        if peer_name:
            for rec in by_unique.values():
                if rec.get("nick") == peer_name:
                    rec = dict(rec)
                    rec["src"] = "name"
                    return rec
        return {}

    def _conversations(self, attempts: int = 6) -> list[dict]:
        """打开面板并抓会话列表，带重试（面板刚打开时列表是空的）。"""
        if not self.open_message_panel():
            return []
        for i in range(attempts):
            items = self.page.evaluate(self.CONV_JS)
            if items:
                return items
            self.page.wait_for_timeout(1500)
        return []

    def dm_list(self) -> list[dict]:
        return [{"name": c["name"], "preview": c["preview"]} for c in self._conversations()]

    def dm_open(self, name: str) -> bool:
        """打开某个会话。必须用真实鼠标点击——JS click 会把面板关掉。

        注意：不再靠"顶部标题"判断是否已打开（那个选择器不可靠，会把
        dm_watch_install 连带弄失败）。改成看会话列表：只剩一个且名字匹配，
        说明当前就停在这个会话里，直接返回，不再点——那一下正是过去
        把消息卡片点开的原因。
        """
        self._close_popups()
        # 是否已经在聊天视图，只认输入框——不能用"会话列表只剩一条"推断：
        # 面板刚弹出时列表是渐进渲染的，常常只先出现一条，于是被误判成
        # "已经打开了"，直接返回、根本不点会话行，结果就停在会话列表。
        for attempt in range(3):
            try:
                in_chat = bool(self.page.evaluate(
                    "() => !!document.querySelector('[data-e2e=\"im-dialog\"]"
                    " div[contenteditable=\"true\"].messageEditorinputArea')"))
            except Exception:
                in_chat = False
            if in_chat:
                return True
            convs = self._conversations()
            # 本地补丁(peerid_20261213)：先按 uid / sec_uid 精确匹配，昵称只做兜底
            rec = self._resolve_target_uid(name) if convs else {}
            uid = str((rec or {}).get("uid") or "")
            sec = str((rec or {}).get("sec") or "")
            if uid or sec:
                for c in convs:
                    parts = str(c.get("conv_id") or "").split(":")
                    if (uid and uid in parts) or (sec and str(c.get("peer_sec") or "") == sec):
                        self._log("dm_open: 按 id 命中「%s」(uid=%s, %s)" % (
                            name, uid or ("sec:" + sec[:12]), (rec or {}).get("src") or "?"))
                        self.page.mouse.click(c["x"], c["y"])
                        self.page.wait_for_timeout(1500)
                        return True
            for c in convs:
                if name in c["name"]:
                    self._log("dm_open: 只能按昵称命中「%s」" % name)
                    self.page.mouse.click(c["x"], c["y"])
                    self.page.wait_for_timeout(1500)
                    return True
            if convs and attempt == 0:
                self._log("dm_open: 列表里暂时没有 %s（%d 条），等一下重试" % (name, len(convs)))
            self.page.wait_for_timeout(600)
        self._log("dm_open: 试了 3 轮仍没进到 %s" % name)
        return False

    WATCH_JS = r"""() => {
        if (window.__dy_watch_installed) return true;
        window.__dy_watch_installed = true;
        window.__dy_events = [];
        window.__dy_trace = [];
        // 本地补丁(msgid_20261228)：所有顶层消息统一按外层消息容器的 data-message-server-id
        // 持久去重。已见编号存 localStorage——跟 profile 走，浏览器整个重启也在。
        // 旧消息重画、换网页元素或内容变了都还是同一个编号；新消息一定有新编号。
        window.__dy_seen_msgids = window.__dy_seen_msgids || new Set();
        try {
            const _savedIds = JSON.parse(localStorage.getItem('__dy_seen_msgids_v1') || '[]');
            if (Array.isArray(_savedIds)) _savedIds.forEach(x => window.__dy_seen_msgids.add(String(x)));
        } catch (e) {}
        const grab = () => {
            const panel = document.querySelector('[data-e2e="im-dialog"]');
            if (!panel) return;
            const all = Array.from(panel.querySelectorAll('[class*="MessageItem"]'));
            const top = all.filter(el => {
                let p = el.parentElement;
                while (p && p !== panel) {
                    if ((p.className || '').toString().includes('MessageItem')) return false;
                    p = p.parentElement;
                }
                return true;
            });
            for (const el of top) {
                const cls = (el.className || '').toString();
                const isQuoteRef = /ShareAwemeref/i.test(cls);
                let isMine = /isFromMe/i.test(cls);
                if (isQuoteRef) isMine = false;
                // 引用块不参与"靠右就是自己发的"位置判定：它挂在对方消息下方，
                // 用位置判会误判成 isMine，适配器就把整条引用丢了。
                if (!isQuoteRef && !isMine && /ShareAweme/i.test(cls)) {
                    const pr = panel.getBoundingClientRect();
                    const inner = el.querySelector('div') || el;
                    const r2 = inner.getBoundingClientRect();
                    // 卡片还没渲染出来（宽度 <= 5）时别急着上报：
                    // 这时候按位置判定会得到 mine=false，于是自己发的转发卡片
                    // 被当成"对方发来的视频"去点开。等下一轮（700ms 后）有了宽度再判。
                    if (r2.width <= 5) continue;
                    isMine = (r2.x + r2.width / 2) > (pr.x + pr.width / 2);
                }
                // 滚出面板可视区的旧消息节点还留在 DOM 里（不是虚拟列表）。
                // 已读集合过期后，它们会被当成新消息重新上报——
                // 2026-11-14 那条隔了 19 小时的"什么玩意会接的鱼"就是这么来的。
                {
                    const panelRect = panel.getBoundingClientRect();
                    const itemRect = el.getBoundingClientRect();
                    if (itemRect.width <= 5) continue;
                    // 引用块（ShareAwemeref）永远渲染在新消息气泡的下方，
                    // 刚发出来时常有一半在面板可视区之外；它又不是"旧消息"，
                    // 所以只挡"整条在面板上方"的，不挡下方。
                    if (isQuoteRef) {
                        if (itemRect.bottom < panelRect.top - 8) continue;
                    } else if (itemRect.bottom < panelRect.top - 8 ||
                               itemRect.top > panelRect.bottom + 8) continue;
                }
                let txt = '';
                const pure = el.querySelector('[class*="pureText"]');
                if (pure) txt = pure.innerText || '';
                let vidUrl = '';
                if (isQuoteRef) {
                    txt = '［引用视频］' + ((el.innerText || '').replace(/\n/g, ' ').trim());
                } else if (/ShareAweme/i.test(cls)) {
                    const nm = el.querySelector('[class*="authorName"]');
                    txt = '［视频］' + (nm ? nm.innerText.trim() : '');
                    const a = el.querySelector('a[href*="/video/"]') || el.closest('a[href*="/video/"]');
                    if (a) vidUrl = a.href || '';
                } else txt = el.innerText || '';
                txt = txt.replace(/\n/g, ' ').trim().slice(0, 300);
                const imgs = [];
                el.querySelectorAll('img').forEach(im => {
                    const ic = (im.className || '').toString();
                    if (/avatar|Avatar|icon|Icon/i.test(ic)) return;
                    const r = im.getBoundingClientRect();
                    if (r.width < 60 || r.height < 60) return;
                    const src = im.src || '';
                    if (!/^https?:/.test(src)) return;
                    if (imgs.indexOf(src) < 0) imgs.push(src);
                });
                // 引用视频的封面只有 40px 高，会被上面的 60px 过滤掉；
                // 但它是区分"引用了哪条视频"的唯一线索，这里补上。
                if (isQuoteRef) {
                    const cov = el.querySelector('img');
                    if (cov) {
                        const cs = cov.currentSrc || cov.src || '';
                        if (/^https?:/.test(cs) && imgs.indexOf(cs) < 0) imgs.push(cs);
                    }
                }
                if (!txt && !imgs.length) continue;
                // 封面的签名参数（x-expires/x-signature）每次都会变，只用路径；
                // 它只留给引用卡片的 qimg 兜底，不再参与普通消息去重。
                let imgId = '';
                if (imgs[0]) {
                    const u = String(imgs[0]);
                    const qi = u.indexOf('?');
                    imgId = qi >= 0 ? u.slice(0, qi) : u;
                }
                const now = Date.now();
                // 本地补丁(msgid_20261228)：所有顶层消息（含自己发的、引用卡片、普通文字/图片/卡片）
                // 统一按外层消息容器的 data-message-server-id 去重：没编号就忽略；编号见过就跳过，
                // 不刷新、不改记录；新编号先登记再上报。不再按文字/首图内容键去重，也不再设 TTL。
                // 她自己的消息同样登记编号（isMine 仍放进事件，由适配器决定是否忽略），避免反复上报。
                let messageId = '';
                try {
                    const holder = el.closest('[data-message-server-id]');
                    messageId = holder ? String(holder.getAttribute('data-message-server-id') || '').trim() : '';
                } catch (e) {}
                if (!messageId || window.__dy_seen_msgids.has(messageId)) continue;
                window.__dy_seen_msgids.add(messageId);
                try {
                    localStorage.setItem('__dy_seen_msgids_v1', JSON.stringify(Array.from(window.__dy_seen_msgids).slice(-2000)));
                } catch (e) {}
                if (isQuoteRef) {
                    const hashes = Array.from(el.querySelectorAll('img')).map(im => {
                        const s = String(im.currentSrc || im.src || '');
                        const m = s.match(/([0-9a-f]{16,})/i);
                        return m ? m[1].toLowerCase() : '';
                    }).filter(Boolean);
                    window.__dy_events.push({
                        text: txt, isMine: false, images: imgs.slice(0, 3),
                        video_url: '', ts: now, kind: 'quote_video',
                        qimg: hashes.length ? hashes.join(',') : imgId, message_id: messageId,
                    });
                    continue;
                }
                if (window.__dy_trace.length < 50) window.__dy_trace.push(txt.slice(0, 30));
                window.__dy_events.push({text: txt, isMine: isMine, images: imgs.slice(0, 3), video_url: vidUrl, ts: now, message_id: messageId});
            }
        };
        grab();
        window.__dy_events = [];
        window.__dy_warm = false;
        // 预热：私信面板的历史消息是渐进渲染的。
        // 固定等 2 秒不够——晚渲染出来的旧消息会被当成新消息上报。
        // 这里改成"条目数连续 3 次不再变化"才开闸，最多等约 15 秒。
        (function prime() {
            let lastN = -1;
            let stable = 0;
            let ticks = 0;
            const step = function () {
                try { grab(); } catch (e) {}
                window.__dy_events = [];
                ticks++;
                let n = 0;
                try {
                    n = document.querySelectorAll('[data-e2e="im-dialog"] [class*="MessageItem"]').length;
                } catch (e) {}
                if (n > 0 && n === lastN) { stable++; } else { stable = 0; lastN = n; }
                if (stable >= 3 || ticks >= 19) {
                    window.__dy_warm = true;
                    return;
                }
                setTimeout(step, 800);
            };
            setTimeout(step, 400);
        })();
        setInterval(function () {
            if (window.__dy_warm) grab();
        }, 700);
        return true;
    }
    """
    def dm_watch_state(self, name: str) -> dict:
        """诊断：监听器是否装着、看到了多少条。"""
        try:
            if not self.page.evaluate("() => !!window.__dy_watch_installed"):
                self.dm_watch_install(name)
                self.page.wait_for_timeout(1500)
            hist = getattr(self, "_event_log", [])
            state = self.page.evaluate(r"""() => ({
                installed: !!window.__dy_watch_installed,
                seen: (window.__dy_seen_msgids instanceof Set) ? window.__dy_seen_msgids.size : 0,
                pending: (window.__dy_events || []).length,
                panelOpen: !!(document.querySelector('[data-e2e="im-dialog"]')
                              && document.querySelector('[data-e2e="im-dialog"]').getClientRects().length),
                lastSeen: Array.from(window.__dy_seen_msgids || []).slice(-3),
                seenPersisted: (function(){ try { return !!localStorage.getItem('__dy_seen_msgids_v1'); } catch(e) { return false; } })(),
            })""")
            state["recent_events"] = hist[-6:]
            return state
        except Exception as e:
            return {"error": str(e)[:120]}
    def dm_watch_install(self, name: str) -> bool:
        """打开会话并注入页面内监听器（捕捉每条新消息，不受虚拟列表限制）。"""
        if self._is_busy() and not getattr(self, "_force_dm", False) and not self._dm_allowed_while_lease():
            return False
        try:
            if "douyin.com" not in (self.page.url or ""):
                self.goto_home()
                self.page.wait_for_timeout(1500)
            if not self.dm_open(name):
                return False
            self.page.wait_for_timeout(1500)
            if not self._dm_in_chat():
                # 本地补丁 dm_heal：dm_open 点了就当成功是静默失败，这里复验
                self._log("dm_watch_install: dm_open 报成功但没进到聊天视图（%s）" % name)
                return False
            # 页面可能被操作过（转发/分享会跳转），每次都确保注入
            ok = self.page.evaluate(self.WATCH_JS)
            return bool(ok)
        except Exception as e:
            log("注入监听失败:", e)
            return False

    _DM_IN_CHAT_JS = r"""() => {
        const el = document.querySelector('[data-e2e="im-dialog"] div[contenteditable="true"].messageEditorinputArea');
        return !!(el && el.getClientRects().length);
    }"""
    _DM_PANEL_OPEN_JS = r"""() => {
        const p = document.querySelector('[data-e2e="im-dialog"]');
        return !!(p && p.getClientRects().length);
    }"""

    def _dm_in_chat(self) -> bool:
        """当前是否真的停在聊天视图（输入框可见）。

        只看节点在不在 DOM 里会误判：面板常驻结构，离开对话时节点可能仍在。
        """
        try:
            return bool(self.page.evaluate(self._DM_IN_CHAT_JS))
        except Exception:
            return False

    def _dm_heal(self, name: str) -> bool:
        """面板开着却停在会话列表时，把它点回对话。30 秒内只尝试一次。

        2026-11-29：__dy_watch_installed 是一次性闩锁，装过之后 dm_events 就再也
        不会调 dm_watch_install；而面板会自己退回列表（分享结束、抖音重渲染），
        于是监听器扫不到消息、也没人把它点回去。
        """
        now = time.time()
        if now - getattr(self, "_dm_heal_at", 0.0) < 30:
            return False
        try:
            if not self.page.evaluate(self._DM_PANEL_OPEN_JS):
                return False  # 面板整个关着：不动它
        except Exception:
            return False
        self._dm_heal_at = now
        self._log("dm_events: 面板停在会话列表，点回 %s（本地补丁 dm_heal）" % name)
        return self.dm_watch_install(name)

    def dm_events(self, name: str) -> list[dict]:
        """取走页面内监听到的新消息（取完即清空）。"""
        if self._is_busy() and not self._dm_allowed_while_lease():
            return []
        try:
            if not self.page.evaluate("() => !!window.__dy_watch_installed"):
                if not self.dm_watch_install(name):
                    return []
            elif not self._dm_in_chat():
                self._dm_heal(name)  # 本地补丁 dm_heal：停在列表就点回去
            items = self.page.evaluate(
                "() => { const e = window.__dy_events || []; window.__dy_events = []; return e; }"
            )
            if items:
                log_alist = getattr(self, "_event_log", None)
                if log_alist is None:
                    self._event_log = []
                    log_alist = self._event_log
                for it in items[-20:]:
                    log_alist.append({"text": str(it.get("text"))[:50],
                                      "mine": bool(it.get("isMine"))})
                del log_alist[:-50]
            return items
        except Exception as e:
            log("取事件失败:", e)
            return []

    def _close_popups(self) -> None:
        """关掉可能挡住界面的全屏图片/弹层。

        注意：视频浮层/详情页开着时这里什么都不做——按 Esc 会先把浮层关掉，
        兜底再点右上角 (1250,60) 也会点到浮层以外。
        """
        try:
            _url = self.page.url or ""
            if "/video/" in _url or "modal_id=" in _url:
                return
        except Exception:
            pass
        try:
            visible = self.page.evaluate(
                "() => !!(document.querySelector('#im-full-screen-popup-container')"
                " && document.querySelector('#im-full-screen-popup-container').getClientRects().length)"
            )
            if visible:
                self.page.keyboard.press("Escape")
                self.page.wait_for_timeout(800)
                still = self.page.evaluate(
                    "() => !!(document.querySelector('#im-full-screen-popup-container')"
                    " && document.querySelector('#im-full-screen-popup-container').getClientRects().length)"
                )
                if still:
                    # 兜底：点右上角关闭
                    self.page.mouse.click(1250, 60)
                    self.page.wait_for_timeout(600)
        except Exception:
            pass
    def send_image(self, target: str, source: str) -> bool:
        """发图片。source 支持本地路径、file:// 本机地址、http(s) 链接、base64:// 数据。"""
        import base64
        import tempfile
        import urllib.request as _req

        source = str(source or "").strip()
        if source.lower().startswith("file://"):
            # 本地补丁(imgpath_20261219)：兜底把 file:///C:/... 地址解码成裸本机路径。
            try:
                from urllib.parse import unquote as _unq, urlparse as _up
                from urllib.request import url2pathname as _u2p
                _u = _up(source)
                _p = _u2p(_unq(_u.path))
                if _u.netloc and _u.netloc.lower() not in ("", "localhost"):
                    _p = "\\\\" + _u.netloc + _p
                source = _p
            except Exception:
                pass
        path = source
        try:
            if source.startswith("base64://"):
                data = base64.b64decode(source[len("base64://"):])
                fd, path = tempfile.mkstemp(suffix=".png")
                with open(fd, "wb") as f:
                    f.write(data)
            elif source.startswith("data:"):
                # data:image/png;base64,xxxx
                head, _, b64 = source.partition(",")
                data = base64.b64decode(b64)
                suffix = ".png"
                if "jpeg" in head or "jpg" in head:
                    suffix = ".jpg"
                elif "gif" in head:
                    suffix = ".gif"
                fd, path = tempfile.mkstemp(suffix=suffix)
                with open(fd, "wb") as f:
                    f.write(data)
            elif source.startswith("http://") or source.startswith("https://"):
                fd, path = tempfile.mkstemp(suffix=".png")
                with _req.urlopen(source, timeout=30) as r, open(fd, "wb") as f:
                    f.write(r.read())
        except Exception as e:
            log("准备图片失败:", e)
            return False

        try:
            import os as _os
            log("发图源:", str(source)[:100], "| 本地存在:", _os.path.exists(path),
                "| 大小:", _os.path.getsize(path) if _os.path.exists(path) else -1)
        except Exception:
            pass

        if not self.open_message_panel():
            return False
        if target and not self.dm_open(target):
            return False
        self.page.wait_for_timeout(1500)

        try:
            ins = self.page.locator('[data-e2e="im-dialog"] input[type=file]')
            if not ins.count():
                log("找不到图片上传输入框")
                return False
            ins.first.set_input_files(path)
            self.page.wait_for_timeout(5000)
            btn = self.page.evaluate(r"""() => {
                const out = [];
                document.querySelectorAll('button,div,span').forEach(el => {
                    const t = (el.innerText || '').trim();
                    if (!/^发送(（\d+）)?$/.test(t)) return;
                    const r = el.getBoundingClientRect();
                    if (r.width < 40) return;
                    out.push({x: r.x + r.width / 2, y: r.y + r.height / 2});
                });
                out.sort((a, b) => b.y - a.y);
                return out[0] || null;
            }""")
            if not btn:
                log("没找到发送按钮")
                return False
            self.page.mouse.click(btn["x"], btn["y"])
            # 等发送面板自然消失（最多 20 秒），期间不要按 Esc，否则会取消发送
            ok = False
            for _ in range(20):
                self.page.wait_for_timeout(1000)
                if self.page.evaluate("() => !document.body.innerText.includes('发送给')"):
                    ok = True
                    break
            if not ok:
                log("图片发送面板未消失，可能失败")
                self._close_popups()
                return False
            log("图片发送面板已消失，等待落盘")
            self.page.wait_for_timeout(1500)
            self._close_popups()
            return True
        except Exception as e:
            log("发图片失败:", e)
            return False

    def ensure_alive(self) -> bool:
        """页面/浏览器被关掉时自动重开，避免服务假装还活着。"""
        try:
            if self.page is not None and not self.page.is_closed():
                try:
                    self.page.evaluate("1")
                    return True
                except Exception:
                    pass
            log("检测到页面已关闭，重新打开浏览器…")
            try:
                self._pw.stop()
            except Exception:
                pass
            self.start()
            return True
        except Exception as e:
            log("重新打开浏览器失败:", e)
            return False
    def dm_card_video_id(self, name: str = "", author: str = "") -> str:
        """点开私信里的分享卡片，读出视频 ID（卡片 DOM 里没有 ID，只能点开看地址）。"""
        import re as _re

        try:
            if not self.open_message_panel():
                log("卡片解析：面板打不开")
                return ""
            self._close_popups()
            if name and not self.dm_open(name):
                log("卡片解析：会话打不开 ", name)
                return ""
            self.page.wait_for_timeout(1500)

            cards = self.page.locator(
                '[data-e2e="im-dialog"] [class*="MessageItemShareAwemecontainer"]'
            )
            count = cards.count()
            log("卡片数量=", count)
            if count == 0:
                return ""

            target = None
            if author:
                for i in range(count):
                    c = cards.nth(i)
                    try:
                        nm = c.locator('[class*="authorName"]').inner_text().strip()
                    except Exception:
                        nm = ""
                    if nm == author:
                        target = c
                        break
            if target is None:
                target = cards.nth(count - 1)

            target.scroll_into_view_if_needed(timeout=5000)
            self.page.wait_for_timeout(500)
            target.click(timeout=8000)
            self.page.wait_for_timeout(4000)

            mid = ""
            for pg in self.ctx.pages:
                u = pg.url or ""
                mm = _re.search(r"modal_id=(\d+)", u) or _re.search(r"/video/(\d+)", u)
                if mm:
                    mid = mm.group(1)
                    log("新标签页取到 ID=", mid)
                    if pg is not self.page:
                        try:
                            pg.close()
                        except Exception:
                            pass
                    break
            if not mid:
                u = self.page.url or ""
                mm = _re.search(r"modal_id=(\d+)", u) or _re.search(r"/video/(\d+)", u)
                if mm:
                    mid = mm.group(1)
            if not mid:
                mid = self.page.evaluate(r"""() => {
                    const v = document.querySelector('video');
                    if (!v) return '';
                    const s = v.currentSrc || v.src || '';
                    const m = s.match(/\/([0-9]{15,})/);
                    return m ? m[1] : '';
                }""")
            log("解析结果 ID=", mid, " URL=", (self.page.url or "")[:70])
            # 故意不按 Esc、不关弹窗：视频是新标签页，主页面的私信面板不受影响，
            # 按 Esc 反而可能把面板关掉，导致监听器失效。
            return str(mid or "")
        except Exception as e:
            log("解析卡片失败:", e)
            return ""
    def dm_last_card(self, name: str = "") -> dict:
        """返回会话里最后一张分享卡片的信息（作者、是否她发的、视频 ID 若能解析）。"""
        try:
            if not self.open_message_panel():
                return {}
            if name and not self.dm_open(name):
                return {}
            self.page.wait_for_timeout(800)
            info = self.page.evaluate(r"""() => {
                const panel = document.querySelector('[data-e2e="im-dialog"]');
                if (!panel) return {};
                const cards = Array.from(panel.querySelectorAll('[class*="MessageItemShareAwemecontainer"]'))
                    .filter(c => c.getBoundingClientRect().width > 50);
                if (!cards.length) return {};
                const c = cards[cards.length - 1];
                const nm = c.querySelector('[class*="authorName"]');
                const pr = panel.getBoundingClientRect();
                const r = c.getBoundingClientRect();
                return {
                    author: nm ? (nm.innerText || '').trim() : '',
                    mine: (r.x + r.width / 2) > (pr.x + pr.width / 2),
                    x: Math.round(r.x),
                    w: Math.round(r.width),
                };
            }""")
            return info or {}
        except Exception as e:
            log("取最后卡片失败:", e)
            return {}

    def dm_quote_title(self, name: str = "", qimg: str = "") -> dict:
        """点开"被引用的那条视频"读标题，读完收掉浮层，私信面板不动。

        qimg 是引用块的封面地址，用来在面板里认出"这一条"引用（同一屏可能有多个）；
        认不出就返回空标题，绝不退回点别人的引用块——那会吐出别的视频的标题。
        """
        out = {"ok": False, "title": ""}
        try:
            if not self.open_message_panel():
                return out
            if name and not self.dm_open(name):
                return out
            self.page.wait_for_timeout(1200)
            rect = None
            for _try in range(3):
                rect = self.page.evaluate(r"""(arg) => {
                const panel = document.querySelector('[data-e2e="im-dialog"]');
                if (!panel) return null;
                const pr = panel.getBoundingClientRect();
                // 抖音的封面地址会换域名/换路径形态（p3/p9/p11、obj/tos-… 与
                // image-cut-tos-priv/…），唯一稳定的是url里的资源哈希，按它比。
                const hashOf = (u) => {
                    const m = String(u || '').match(/([0-9a-f]{16,})/i);
                    return m ? m[1].toLowerCase() : '';
                };
                const wantRaw = arg && arg.qimg ? String(arg.qimg) : '';
                const wants = wantRaw ? wantRaw.split(',').map(x => hashOf(x) || x).filter(Boolean) : [];
                const cands = Array.from(panel.querySelectorAll('[class*="ShareAwemerefContainer"]'))
                    .filter(e => {
                        const r = e.getBoundingClientRect();
                        if (!(r.width > 50 && r.height > 10 &&
                              r.bottom > pr.top && r.top < pr.bottom)) return false;
                        if (!wants.length) return true;
                        // 引用块里除了封面还有播放遮罩等 img，任一命中即可
                        return Array.from(e.querySelectorAll('img')).some(im => {
                            const raw = String(im.currentSrc || im.src || '');
                            const s = hashOf(raw) || raw.split('?')[0];
                            if (!s) return false;
                            return wants.some(x => s === x || s.indexOf(x) === 0 || x.indexOf(s) === 0);
                        });
                    });
                if (!cands.length) return null;
                const e = cands[cands.length - 1];
                const r = e.getBoundingClientRect();
                const nodeHashes = Array.from(e.querySelectorAll('img')).map(im => {
                    const s = String(im.currentSrc || im.src || '');
                    const m = s.match(/([0-9a-f]{16,})/i);
                    return m ? m[1].toLowerCase() : '';
                }).filter(Boolean);
                return {x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2),
                        cands: cands.length, nodeHashes: nodeHashes,
                        ypos: Math.round(r.y)};
            }""", {"qimg": qimg or ""})
            if not rect:
                return out
            before = {id(pg) for pg in self.ctx.pages}
            self.page.mouse.click(rect["x"], rect["y"])
            self.page.wait_for_timeout(4000)
            page = None
            for pg in self.ctx.pages:
                if id(pg) not in before:
                    page = pg
                    break
            new_tab = page is not None
            if page is None:
                page = self.page
            try:
                out["title"] = page.evaluate(r"""() => {
                    const og = document.querySelector('meta[property="og:title"]');
                    let t = og ? (og.getAttribute('content') || '') : '';
                    if (!t) {
                        const d = document.querySelector('[data-e2e="video-desc"]');
                        if (d) t = (d.innerText || '').trim();
                    }
                    if (!t) t = document.title || '';
                    return t.replace(/\s+/g, ' ').trim().slice(0, 120);
                }""") or ""
            except Exception:
                pass
            if not new_tab:
                # 同页浮层：整页 og:title/document.title 可能是推荐流里别的视频，
                # 只认浮层容器里那一条的 video-desc。
                try:
                    _t2 = page.evaluate(r"""() => {
                        const modal = document.querySelector('[data-e2e="modal-video-container"]');
                        let t = '';
                        if (modal) {
                            const inView = (r) => (r.height > 0 && r.bottom > 0 && r.y < innerHeight);
                            modal.querySelectorAll('[data-e2e="video-desc"]').forEach(el => {
                                if (t) return;
                                if (inView(el.getBoundingClientRect())) t = (el.innerText || '').trim();
                            });
                        }
                        return t.replace(/\s+/g, ' ').trim().slice(0, 120);
                    }""") or ""
                    if _t2:
                        out["title"] = _t2
                except Exception:
                    pass
            out["ok"] = bool(out["title"])
            log("quote_title want=%s cands=%s node=%s y=%s mode=%s title=%s" % (
                (qimg or "")[:60],
                rect.get("cands"), ",".join((rect.get("nodeHashes") or [])[:3])[:60],
                rect.get("ypos"), "newtab" if new_tab else "same",
                (out["title"] or "")[:40],
            ))
            try:
                if new_tab:
                    page.close()
                else:
                    self.page.keyboard.press("Escape")
                    self.page.wait_for_timeout(800)
            except Exception:
                pass
            return out
        except Exception as e:
            log("quote_title 失败:", e)
            return out


    def dm_comment_video_id(self, name: str = "", title: str = "") -> dict:
        """点开"转发评论"卡片，返回 {"modal_id": 视频ID, "text": 卡片当前文字}。

        面板里可能同时挂着好几条转发评论：按"来自视频 <标题前缀>"认准这一条，
        只点面板可视区内的卡片，并且点封面（卡片左边是文字、右边是封面，点封面才开视频）。
        """
        import re as _re

        try:
            if not self.open_message_panel():
                return ""
            if name and not self.dm_open(name):
                return ""
            self._scroll_messages_bottom()
            self.page.wait_for_timeout(800)
            rect = None
            for _try in range(3):
                rect = self.page.evaluate(r"""(arg) => {
                const panel = document.querySelector('[data-e2e="im-dialog"]');
                if (!panel) return null;
                const pr = panel.getBoundingClientRect();
                const all = Array.from(panel.querySelectorAll('[class*="MessageItem"]'));
                const top = all.filter(el => {
                    let p = el.parentElement;
                    while (p && p !== panel) {
                        if ((p.className || '').toString().includes('MessageItem')) return false;
                        p = p.parentElement;
                    }
                    return true;
                });
                const want = (arg && arg.title) ? String(arg.title).trim().slice(0, 10) : '';
                let hits = top.filter(el => {
                    const t = (el.innerText || '').replace(/\n/g, ' ');
                    if (t.indexOf('来自视频') < 0 && t.indexOf('来自图文') < 0) return false;
                    if (want && t.indexOf(want) < 0) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 60 && r.height > 20;
                });
                // 只认面板可视区内的卡片：点面板外的坐标不会触发任何东西
                hits = hits.filter(el => {
                    const r = el.getBoundingClientRect();
                    return r.bottom > pr.top + 4 && r.top < pr.bottom - 4;
                });
                if (!hits.length) return null;
                hits.sort((a, b) => b.getBoundingClientRect().y - a.getBoundingClientRect().y);
                const e = hits[0];
                const im = Array.from(e.querySelectorAll('img'))
                    .map(im => ({im: im, r: im.getBoundingClientRect()}))
                    .filter(x => x.r.width > 24 && x.r.height > 24)
                    .sort((a, b) => b.r.x - a.r.x)[0];
                const t = im ? im.r : e.getBoundingClientRect();
                return {x: Math.round(t.x + t.width / 2), y: Math.round(t.y + t.height / 2),
                        text: (e.innerText || '').replace(/\n/g, ' ').slice(0, 60)};
                }""", {"title": title or ""})
                if not rect:
                    break
                # 卡片是先渲染占位、后填内容的：拿到"当前评论不可见"就等一会儿重读
                if "当前评论不可见" not in str(rect.get("text") or ""):
                    break
                self.page.wait_for_timeout(800)
            if not rect:
                log("comment_id: 没找到可视区内的转发评论卡片（title=%s）" % (title or "")[:30])
                return {}
            before = {id(pg) for pg in self.ctx.pages}
            self.page.mouse.click(rect["x"], rect["y"])
            self.page.wait_for_timeout(3500)
            mid = ""
            for pg in self.ctx.pages:
                u = pg.url or ""
                m = _re.search(r"modal_id=(\d+)", u) or _re.search(r"/video/(\d+)", u)
                if m:
                    mid = m.group(1)
                    if id(pg) not in before:
                        try:
                            pg.close()
                        except Exception:
                            pass
                    break
            if not mid:
                u = self.page.url or ""
                m = _re.search(r"modal_id=(\d+)", u) or _re.search(r"/video/(\d+)", u)
                if m:
                    mid = m.group(1)
            if not mid:
                mid = self.page.evaluate(r"""() => {
                    const v = document.querySelector('video');
                    if (!v) return '';
                    const s = v.currentSrc || v.src || '';
                    const m = s.match(/\/([0-9]{15,})/);
                    return m ? m[1] : '';
                }""")
            log("解析结果 ID=", mid, " URL=", (self.page.url or "")[:70])
            # 和正常分享卡片一样：故意不按 Esc、不关浮层。
            # 浮层留着，后面看视频/取评论都在这上面，不会再掉回详情页。
            log("comment_id: text=%s mid=%s" % (rect.get("text", "")[:40], mid))
            return {"modal_id": str(mid or ""), "text": str(rect.get("text") or "")}
        except Exception as e:
            log("comment_id 失败:", e)
            return {}


    def dm_classes(self, name: str = "") -> dict:
        """诊断：列出会话里所有消息元素的类名与文本。"""
        try:
            if not self.open_message_panel():
                return {}
            if name and not self.dm_open(name):
                return {}
            self.page.wait_for_timeout(1200)
            return self.page.evaluate(r"""() => {
                const panel = document.querySelector('[data-e2e="im-dialog"]');
                if (!panel) return {};
                const els = Array.from(panel.querySelectorAll('div[class*="MessageItem"], div[class*="messageItem"]'));
                const rows = els.map(el => {
                    const r = el.getBoundingClientRect();
                    return {
                        cls: (el.className || '').toString().slice(0, 80),
                        text: (el.innerText || '').replace(/\n/g, ' ').slice(0, 50),
                        w: Math.round(r.width),
                    };
                }).filter(x => x.w > 40);
                return {total: els.length, rows: rows.slice(-25)};
            }""")
        except Exception as e:
            log("dm_classes 失败:", e)
            return {}
    def dm_inspect(self, name: str = "", limit: int = 10) -> list:
        """诊断：列出会话里最后几条消息的类名/文本/发送方。"""
        try:
            if not self.open_message_panel():
                return []
            if name and not self.dm_open(name):
                return []
            self.page.wait_for_timeout(1500)
            return self.page.evaluate(r"""(limit) => {
                const panel = document.querySelector('[data-e2e="im-dialog"]');
                if (!panel) return [];
                const all = Array.from(panel.querySelectorAll('[class*="MessageItem"]'));
                const top = all.filter(el => {
                    let p = el.parentElement;
                    while (p && p !== panel) {
                        if ((p.className || '').toString().includes('MessageItem')) return false;
                        p = p.parentElement;
                    }
                    return true;
                });
                return top.slice(-limit).map(el => {
                    const r = el.getBoundingClientRect();
                    return {
                        cls: (el.className || '').toString().slice(0, 60),
                        text: (el.innerText || '').replace(/\n/g, ' ').slice(0, 60),
                        x: Math.round(r.x), w: Math.round(r.width),
                        mine: /isFromMe/i.test((el.className || '').toString()),
                    };
                });
            }""", int(limit))
        except Exception as e:
            log("inspect 失败:", e)
            return []
    def dm_latest(self, name: str) -> dict:
        """从会话列表拿最新一条预览，不打开会话（避开虚拟列表滚不动的问题）。"""
        for attempt in range(2):
            items = self._conversations()
            for c in items:
                if name in c["name"]:
                    preview = c.get("preview", "")
                    parts = [p.strip() for p in preview.split(" / ") if p.strip()]
                    text = parts[-1] if parts else ""
                    return {"name": c["name"], "preview": preview, "text": text}
            # 第一次没找到：只记一笔，不再回首页。
            # 这里回首页会把正在进行的转发/看视频从作品页踢走，代价太大。
            if attempt == 0:
                log("dm_latest: 会话列表里没找到 %s，不强制回首页" % name)
        return {}

    def dm_fresh_read(self, name: str, limit: int = 20) -> list[dict]:
        """刷新页面 → 打开会话 → 读消息，确保消息是最新的。"""
        try:
            self.page.reload(wait_until="domcontentloaded", timeout=45000)
            self.page.wait_for_timeout(3000)
        except Exception:
            pass
        if name and not self.dm_open(name):
            return []
        self._scroll_messages_bottom()
        return self.dm_read(limit)

    def _scroll_messages_bottom(self) -> None:
        """把消息列表滚到底，否则虚拟列表只渲染之前的位置。"""
        try:
            self.page.evaluate(r"""() => {
                const panel = document.querySelector('[data-e2e="im-dialog"]');
                if (!panel) return;
                const list = Array.from(panel.querySelectorAll('div'))
                    .filter(e => e.scrollHeight > e.clientHeight + 40);
                list.forEach(e => { e.scrollTop = e.scrollHeight; });
            }""")
            self.page.wait_for_timeout(1500)
        except Exception:
            pass

    def dm_read(self, limit: int = 20, refresh: bool = False) -> list[dict]:
        """读私信。refresh=True 时先刷新页面，确保能看到最新消息。"""
        if refresh:
            try:
                self.page.reload(wait_until="domcontentloaded", timeout=45000)
                self.page.wait_for_timeout(2500)
            except Exception:
                pass
        if not self.open_message_panel():
            return []
        self._scroll_messages_bottom()
        msgs = self.page.evaluate(r"""() => {
            const panel = document.querySelector('[data-e2e="im-dialog"]');
            if (!panel) return [];
            const all = Array.from(panel.querySelectorAll('[class*="MessageItem"]'));
            // 只保留最外层消息节点，去掉头像/昵称/播放图标等嵌套子节点
            const top = all.filter(el => {
                let p = el.parentElement;
                while (p && p !== panel) {
                    if ((p.className || '').toString().includes('MessageItem')) return false;
                    p = p.parentElement;
                }
                return true;
            });
            const panelRect = panel.getBoundingClientRect();
            const centerX = panelRect.x + panelRect.width / 2;
            return top.map(el => {
                const cls = (el.className || '').toString();
                const isVideo = /ShareAweme|ShareVideo/i.test(cls);
                let text = '';
                if (isVideo) {
                    const name = el.querySelector('[class*="authorName"]');
                    text = '［视频］' + (name ? name.innerText.trim() : '');
                } else {
                    const pure = el.querySelector('[class*="pureText"]');
                    text = (pure ? pure.innerText : el.innerText) || '';
                }
                const isMine = (() => {
                    if (/isFromMe/i.test(cls)) return true;
                    // 分享卡片没有 isFromMe：用它在面板里的左右位置判断
                    if (!isVideo) return false;
                    const pr = panel.getBoundingClientRect();
                    const inner = el.querySelector('div') || el;
                    const r2 = inner.getBoundingClientRect();
                    if (r2.width < 5) return false;
                    return (r2.x + r2.width / 2) > (pr.x + pr.width / 2);
                })();
                return { type: isVideo ? 'video' : 'text',
                         text: text.trim().slice(0, 300),
                         cls: cls.split(' ')[0], isMine };
            }).filter(x => x.text);
        }""")
        return msgs[-limit:]

    def dm_send(self, text: str) -> bool:
        t_diag_start = time.monotonic()
        self._close_popups()
        if not self.open_message_panel():
            try:
                self._dm_send_diag("panel_fail", text, elapsed_ms=(time.monotonic() - t_diag_start) * 1000.0)
            except Exception as e:
                log("dm_send诊断: stage=panel_fail err=%r" % (e,))
            return False
        editor = self.page.locator('div[contenteditable="true"].messageEditorinputArea').first
        if not editor.count():
            log("找不到输入框")
            try:
                self._dm_send_diag("editor_missing", text, elapsed_ms=(time.monotonic() - t_diag_start) * 1000.0)
            except Exception as e:
                log("dm_send诊断: stage=editor_missing err=%r" % (e,))
            return False
        editor.click()
        self.page.wait_for_timeout(400)
        self.page.keyboard.insert_text(text)
        self.page.wait_for_timeout(600)

        try:
            self._dm_send_diag("before_enter", text, elapsed_ms=(time.monotonic() - t_diag_start) * 1000.0)
        except Exception as e:
            log("dm_send诊断: stage=before_enter err=%r" % (e,))
        # 按回车发送；等 1.2 秒后检查这一次的结果，不再找按钮兜底
        t_diag_enter = time.monotonic()
        self.page.keyboard.press("Enter")
        self.page.wait_for_timeout(1200)
        sent = self.page.evaluate(r"""(text) => {
            const box = document.querySelector('[data-e2e="im-dialog"]');
            if (!box) return false;
            return (box.innerText || '').includes(text.slice(0, 12));
        }""", text)
        try:
            t_diag_check = time.monotonic()
            self._dm_send_diag("after_check", text, sent=sent, elapsed_ms=(t_diag_check - t_diag_enter) * 1000.0, total_ms=(t_diag_check - t_diag_start) * 1000.0)
        except Exception as e:
            log("dm_send诊断: stage=after_check err=%r" % (e,))
        if not sent:
            try:
                self.page.wait_for_timeout(1000)
                t_diag_late = time.monotonic()
                self._dm_send_diag("late_check", text, sent=sent, elapsed_ms=(t_diag_late - t_diag_enter) * 1000.0, total_ms=(t_diag_late - t_diag_start) * 1000.0)
            except Exception as e:
                log("dm_send诊断: stage=late_check err=%r" % (e,))
        return bool(sent)

    def _dm_send_diag(self, stage: str, text: str = "", sent=None, elapsed_ms=None, total_ms=None) -> None:
        """dm_send 的只读现场诊断：只记状态/标志/长度/受控短预览，不记原文，不改判断、返回值或发送动作。"""
        def _err(exc):
            return ("%s: %s" % (type(exc).__name__, exc)).replace("\r", " ").replace("\n", " ")[:80]
        try:
            head = "dm_send诊断: stage=%s" % (stage,)
            try:
                head += " busy=%s" % (self._is_busy(),)
            except Exception as e:
                head += " busy=unknown err=%s" % (_err(e),)
            if elapsed_ms is not None:
                head += " elapsed_ms=%d" % (int(round(elapsed_ms)),)
            if total_ms is not None:
                head += " total_ms=%d" % (int(round(total_ms)),)
            if sent is not None:
                head += " sent=%s result=%s" % (sent, "HIT" if sent else "MISS")
            try:
                obs = self.page.evaluate(r"""(arg) => {
                    const txt = arg && arg.text ? String(arg.text) : '';
                    const p12 = txt.slice(0, 12);
                    const box = document.querySelector('[data-e2e="im-dialog"]');
                    const ed = document.querySelector('div[contenteditable="true"].messageEditorinputArea');
                    const bt = box ? (box.innerText || '') : '';
                    const et = ed ? (ed.innerText || '') : '';
                    const out = {
                        box_exists: !!box,
                        box_visible: !!box && box.getClientRects().length > 0,
                        editor_exists: !!ed,
                        editor_visible: !!ed && ed.getClientRects().length > 0,
                        editor_len: et.length,
                        panel_len: bt.length,
                        prefix_at_editor_start: !!ed && et.trim().startsWith(p12),
                        prefix_len: p12.length,
                        prefix_hit_box: !!box && bt.includes(p12),
                        prefix_hit_editor: !!ed && et.includes(p12),
                        warm: typeof window.__dy_warm !== 'undefined' ? String(!!window.__dy_warm) : 'unknown'
                    };
                    let u = '';
                    let view = 'other';
                    try {
                        const full = String(location.href || '');
                        u = full.split('#')[0].split('?')[0];
                        if (full.includes('/video/') || full.includes('modal_id')) view = 'share_or_video_overlay';
                        else if (out.box_exists && out.box_visible) view = 'dm_panel_visible';
                    } catch (e) { u = ''; view = 'other'; }
                    out.url_clean = u;
                    out.view = view;
                    return out;
                }""", {"text": text})
                url_clean = str(obs.get("url_clean") or "")
                m = re.search(r"/video/([^/?#]+)", url_clean)
                box_txt = "exists:%s,visible:%s" % (bool(obs.get("box_exists")), bool(obs.get("box_visible")))
                ed_txt = "exists:%s,visible:%s,text_len:%d" % (bool(obs.get("editor_exists")), bool(obs.get("editor_visible")), int(obs.get("editor_len") or 0))
                log(" ".join([
                    head,
                    "view=%s" % (obs.get("view") or "unknown",),
                    "url=%s" % (url_clean[:90] or "-",),
                    "mid=%s" % (m.group(1) if m else "-",),
                    "box=%s" % (box_txt,),
                    "editor=%s" % (ed_txt,),
                    "panel_len=%d" % (int(obs.get("panel_len") or 0),),
                    "prefix_at_editor_start=%s" % (bool(obs.get("prefix_at_editor_start")),),
                    "prefix_len=%d" % (int(obs.get("prefix_len") or 0),),
                    "prefix_hit_box=%s" % (bool(obs.get("prefix_hit_box")),),
                    "prefix_hit_editor=%s" % (bool(obs.get("prefix_hit_editor")),),
                    "warm=%s" % (obs.get("warm") or "unknown",),
                ]))
            except Exception as e:
                log(head + " warm=unknown err=" + _err(e))
        except Exception as e:
            try:
                log("dm_send诊断: stage=%s err=%r" % (stage, e))
            except Exception:
                pass


# ---------------- CLI ----------------

def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return 2
    cmd = args[0]
    with DouyinBridge(headless=False) as b:
        if not b.logged_in():
            log("未登录，请先运行 login.py")
            return 1

        if cmd == "feed":
            n = int(args[1]) if len(args) > 1 else 6
            items = b.feed(n)
            print(json.dumps(items, ensure_ascii=False, indent=2))
            b.screenshot("feed_cli.png")
            log("抓到", len(items), "条")

        elif cmd == "dm-list":
            if not b.open_message_panel():
                return 1
            print(json.dumps(b.dm_list(), ensure_ascii=False, indent=2))
            b.screenshot("dm_list.png")

        elif cmd == "dm-read":
            if len(args) > 1 and args[1]:
                b.dm_open(args[1])
            print(json.dumps(b.dm_read(), ensure_ascii=False, indent=2))
            b.screenshot("dm_read.png")

        elif cmd == "dm-send":
            if len(args) < 3:
                print("用法: dm-send <会话名> <文本>")
                return 2
            b.dm_open(args[1])
            print("发送结果:", b.dm_send(args[2]))
            b.screenshot("dm_send.png")

        else:
            print("未知命令:", cmd)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
