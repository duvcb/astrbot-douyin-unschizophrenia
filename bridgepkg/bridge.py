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
CARD = '[data-e2e="alink-item"]'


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


QUIET_SECONDS = 60   # 页面操作结束后，这段时间内私信也不许碰页面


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
                self._busy_until = time.time() + QUIET_SECONDS
            except Exception:
                pass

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
        self._cards_at: float = 0.0
        self._title_ids: dict[str, str] = {}

    # ---------- 生命周期 ----------

    def start(self):
        os.makedirs(OUT, exist_ok=True)
        self._pw = sync_playwright().start()
        self.ctx = self._pw.chromium.launch_persistent_context(
            PROFILE,
            headless=self.headless,
            viewport={"width": 1280, "height": 900},
            args=["--disable-blink-features=AutomationControlled",
                  "--window-position=2000,2000"],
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

    @staticmethod
    def _parse_card(text: str) -> dict:
        lines = [x.strip() for x in text.split("\n") if x.strip()]
        duration = next((x for x in lines if re.match(r"^\d{1,2}:\d{2}$", x)), "")
        likes = ""
        desc = ""
        for x in lines:
            if re.match(r"^\d+(\.\d+)?万?$", x) and not likes:
                likes = x
                continue
            if x.startswith("@") or x.startswith("·"):
                continue
            if len(x) > len(desc) and not re.match(r"^\d{1,2}:\d{2}$", x):
                desc = x
        author = next((x for x in lines if x.startswith("@")), "")
        date = ""
        for x in lines:
            if "·" in x:
                date = x.lstrip("· ").strip()
                break
        return {"duration": duration, "likes": likes, "desc": desc,
                "author": author, "date": date}

    def _is_busy(self) -> bool:
        """只有正在操作页面时才算忙（刷视频/转发/读评论）。

        这里原来还留了 60 秒静默窗口，结果转发结束后她想补的那句感想
        发不出去（面板打不开、/dm/send 直接 400）。改成操作一结束立刻放开。
        """
        return int(getattr(self, "_busy", 0)) > 0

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
        """开作品页后主动把私信监听装一遍，关掉面板，再回去点分享。

        页面一跳转，window.__dy_watch_installed 就没了；插件下一次轮询
        （2~3 秒一次）会重装监听，而重装第一步就是把面板弹出来——正好
        盖在作品页上，把点击位置挤歪。这里先把它装好再关掉，后面整个
        转发过程插件就不会再去重装。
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
        self._cards_at = time.time()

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
            try:
                self.page.bring_to_front()
            except Exception:
                pass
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
            try:
                self.page.bring_to_front()
            except Exception:
                pass
    def probe_comment_icon(self) -> dict:
        """只读探针：列出可能是评论按钮的元素及其坐标。查完删掉。"""
        try:
            return self.page.evaluate(r"""() => {
                const seen = new Set();
                const out = [];
                const push = (el, why) => {
                    if (!el || seen.has(el)) return;
                    const r = el.getBoundingClientRect();
                    if (r.width < 4 || r.height < 4) return;
                    seen.add(el);
                    out.push({
                        why: why,
                        tag: el.tagName,
                        e2e: el.getAttribute('data-e2e') || '',
                        cls: String(el.className || '').slice(0, 50),
                        aria: el.getAttribute('aria-label') || '',
                        text: (el.innerText || '').trim().slice(0, 16),
                        cx: Math.round(r.x + r.width / 2),
                        cy: Math.round(r.y + r.height / 2),
                        w: Math.round(r.width),
                        h: Math.round(r.height),
                    });
                };
                document.querySelectorAll('[data-e2e*="comment" i]').forEach(e => push(e, 'e2e-comment'));
                document.querySelectorAll('[aria-label*="评论"], [title*="评论"]').forEach(e => push(e, 'label'));
                const nums = [];
                document.querySelectorAll('div,span').forEach(el => {
                    if (el.children.length) return;
                    const t = (el.innerText || '').trim();
                    if (!/^\d+(\.\d+)?万?$/.test(t)) return;
                    const r = el.getBoundingClientRect();
                    if (r.width < 5 || r.x < innerWidth * 0.75) return;
                    nums.push({text: t, cx: Math.round(r.x + r.width / 2), cy: Math.round(r.y + r.height / 2)});
                });
                nums.sort((a, b) => a.cy - b.cy);
                return {
                    url: String(location.href).slice(0, 130),
                    viewport: {w: innerWidth, h: innerHeight},
                    candidates: out.slice(0, 40),
                    rightNumbers: nums.slice(0, 8),
                };
            }""") or {}
        except Exception as e:
            return {"error": "%s: %s" % (type(e).__name__, e)}

    CLICK_JS = r"""() => {
        if (window.__click_watch) return true;
        window.__click_watch = true;
        window.__clicks = window.__clicks || [];
        const note = (e) => {
            try {
                const el = document.elementFromPoint(e.clientX, e.clientY);
                const arr = window.__clicks;
                arr.push({
                    t: Date.now(),
                    x: e.clientX, y: e.clientY,
                    tag: el ? el.tagName : '',
                    cls: el ? String(el.className || '').slice(0, 50) : '',
                    e2e: el ? (el.getAttribute('data-e2e') || '') : '',
                    text: el ? (el.innerText || '').trim().slice(0, 20) : '',
                    url: String(location.href).slice(0, 90),
                });
                if (arr.length > 500) arr.splice(0, arr.length - 500);
            } catch (err) {}
        };
        document.addEventListener('mousedown', note, true);
        document.addEventListener('click', note, true);
        return true;
    }"""

    def _install_click_recorder(self) -> None:
        """幂等：页面跳转后重新装上点击记录器（只记录，不拦不点）。"""
        try:
            self.page.evaluate(self.CLICK_JS)
        except Exception:
            pass

    def probe_clicks(self, clear: bool = True) -> dict:
        """只读探针：返回页面里记录到的点击。用完删掉。"""
        try:
            items = self.page.evaluate(
                "() => { const a = window.__clicks || []; if (%s) window.__clicks = []; return a; }"
                % ("true" if clear else "false")
            ) or []
            return {"count": len(items), "items": items[-60:]}
        except Exception as e:
            return {"error": "%s: %s" % (type(e).__name__, e)}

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

    def probe_dm_items(self, name: str = "") -> dict:
        """只读探测：列出私信面板每条消息的类名、位置，以及两种左右判定结果。"""
        try:
            if not self.open_message_panel():
                return {"error": "面板打不开"}
            if name and not self.dm_open(name):
                return {"error": "会话打不开"}
            self.page.wait_for_timeout(1200)
            return self.page.evaluate(r"""() => {
                const panel = document.querySelector('[data-e2e="im-dialog"]');
                if (!panel) return {error: 'no panel'};
                const pr = panel.getBoundingClientRect();
                const pcx = pr.x + pr.width / 2;
                const all = Array.from(panel.querySelectorAll('[class*="MessageItem"]'));
                const tops = all.filter(el => {
                    let p = el.parentElement;
                    while (p && p !== panel) {
                        if ((String(p.className || '')).includes('MessageItem')) return false;
                        p = p.parentElement;
                    }
                    return true;
                });
                const rows = tops.map(el => {
                    const cls = String(el.className || '');
                    const r = el.getBoundingClientRect();
                    const cx = r.x + r.width / 2;
                    let ancMe = false;
                    let p = el.parentElement;
                    for (let i = 0; i < 4 && p && p !== panel; i++, p = p.parentElement) {
                        if (/isFromMe/i.test(String(p.className || ''))) { ancMe = true; break; }
                    }
                    const selfMe = /isFromMe/i.test(cls);
                    let innerMe = false;
                    const inner = el.querySelector('div');
                    if (inner) {
                        const r2 = inner.getBoundingClientRect();
                        if (r2.width > 5) innerMe = (r2.x + r2.width / 2) > pcx;
                    }
                    return {
                        cls: cls.slice(0, 60),
                        w: Math.round(r.width),
                        x: Math.round(r.x),
                        cx: Math.round(cx),
                        text: (el.innerText || '').replace(/\n/g, ' ').slice(0, 26),
                        selfMe: selfMe,
                        ancMe: ancMe,
                        innerMe: innerMe,
                        outerMe: r.width > 5 ? (cx > pcx) : null,
                    };
                }).filter(x => x.w > 20);
                return {panelCenter: Math.round(pcx), total: tops.length, rows: rows.slice(-22)};
            }""") or {}
        except Exception as e:
            return {"error": "%s: %s" % (type(e).__name__, e)}

    @_busy_guard
    def probe_comment_raw(self, mid: str = "", modal: bool = False,
                          rounds: int = 3, nav: bool = True) -> dict:
        """只读探测：评论区每条评论的原始结构，用于确认点赞数在两种布局里的位置。"""
        out = {"mode": "modal" if modal else "detail", "url": "", "items": []}
        try:
            if not nav:
                # nav=0：只看当前页面，不动它（用户已经手动展开展开好了）
                out["url"] = self.page.url or ""
                rounds = 0
            elif modal:
                self._open_by_modal_id(mid)
            else:
                self.page.goto("https://www.douyin.com/video/%s" % mid,
                               wait_until="domcontentloaded", timeout=60000)
                self.page.wait_for_timeout(3500)
            out["url"] = self.page.url or ""
            # 浮页的评论区默认是收起的：先点一下右侧评论图标，否则一条都读不到
            if modal:
                try:
                    n0 = self.page.evaluate(
                        "() => document.querySelectorAll("
                        "'[data-e2e=\"comment-item\"], [class*=\"comment-item\"]').length")
                except Exception:
                    n0 = 0
                if not n0:
                    try:
                        self._settle_before_click(None, buffer_ms=1000)
                        self.page.mouse.click(901, 596)
                        self._log("probe_comment_raw: 点了浮页评论图标 (901,596)")
                        self.page.wait_for_timeout(2500)
                    except Exception as e:
                        self._log("probe_comment_raw: 点评论图标失败 %s" % e)
            for _ in range(max(1, rounds)):
                try:
                    self._scroll_comments_once()
                except Exception:
                    pass
                self.page.wait_for_timeout(1200)
            data = self.page.evaluate(r"""() => {
                const items = [...document.querySelectorAll('[data-e2e="comment-item"], [class*="comment-item"]')];
                const TIME = /(周|月|天|小时|分钟|刚刚)/;
                const NUM = /^\d[\d,\.]*\s*(万|w|W)?$/;
                const rows = [];
                for (const it of items) {
                    const r = it.getBoundingClientRect();
                    if (r.width < 100) continue;
                    const leaves = [...it.querySelectorAll('*')].filter(e => !e.children.length);
                    let timeEl = null;
                    for (const el of leaves) {
                        const t = (el.innerText || '').trim();
                        if (!t || t.length > 40) continue;
                        if (TIME.test(t) && t.includes('·')) { timeEl = el; break; }
                    }
                    const nums = [];
                    for (const el of leaves) {
                        const t = (el.innerText || '').trim();
                        if (!NUM.test(t)) continue;
                        const rr = el.getBoundingClientRect();
                        nums.push({
                            text: t,
                            cls: String(el.className || '').slice(0, 50),
                            x: Math.round(rr.x), y: Math.round(rr.y),
                        });
                    }
                    const tr = timeEl ? timeEl.getBoundingClientRect() : null;
                    let plus = null;
                    if (tr) {
                        for (const n of nums) {
                            const d = Math.abs(n.y - (tr.y + tr.height / 2));
                            if (plus === null || d < plus.d) plus = {d: Math.round(d), text: n.text, cls: n.cls, x: n.x, y: n.y};
                        }
                    }
                    rows.push({
                        cls: String(it.className || '').slice(0, 50),
                        lines: (it.innerText || '').split('\n').map(s => s.trim()).filter(Boolean).slice(0, 8),
                        time: timeEl ? {text: (timeEl.innerText || '').trim(),
                                        cls: String(timeEl.className || '').slice(0, 50),
                                        y: Math.round(tr.y)} : null,
                        nums: nums.slice(0, 6),
                        nearestNum: plus,
                    });
                    if (rows.length >= 8) break;
                }
                return rows;
            }""") or []
            out["items"] = data
        except Exception as e:
            out["error"] = "%s: %s" % (type(e).__name__, e)
        return out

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

    def _find_comment_icon_xy(self):
        """动态定位浮页右侧的评论图标，返回 (x, y)；找不到返回 None。"""
        try:
            return self.page.evaluate(r"""() => {
                const out = [];
                document.querySelectorAll('[data-e2e="feed-comment-icon"]').forEach(el => {
                    const r = el.getBoundingClientRect();
                    if (r.width > 10 && r.height > 10 && r.x > innerWidth * 0.6) {
                        out.push({x: Math.round(r.x + r.width / 2),
                                  y: Math.round(r.y + r.height / 2),
                                  area: r.width * r.height});
                    }
                });
                if (!out.length) return null;
                out.sort((a, b) => b.area - a.area);
                return {x: out[0].x, y: out[0].y};
            }""")
        except Exception:
            return None

    @_busy_guard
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

    def _open_comments(self) -> bool:
        """点右侧第二个图标打开评论面板。"""
        nums = self.page.evaluate(r"""() => {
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
        if len(nums) < 2:
            return False
        self.page.mouse.click(nums[1]["x"], nums[1]["y"] - 28)
        self.page.wait_for_timeout(4000)
        return True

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
            self._log("back_to_feed 失败:", e)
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
            self._settle_dm(target)         # 同样先把私信面板装好再关掉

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
            if res.get("ok"):
                self._click_close_detail()
            return res
        finally:
            try:
                self._close_extra_pages()
            except Exception:
                pass

    def _open_by_modal_id(self, mid: str) -> None:
        """按视频 id 直开弹窗；jingxuan 打不开时退回 /video/{id}。"""
        self.page.goto(f"https://www.douyin.com/jingxuan?modal_id={mid}",
                       wait_until="domcontentloaded", timeout=60000)
        try:
            self.page.reload(wait_until="domcontentloaded", timeout=60000)
        except Exception:
            pass
        self.page.wait_for_timeout(4000)
        if mid not in (self.page.url or ""):
            try:
                self.page.goto(f"https://www.douyin.com/video/{mid}",
                               wait_until="domcontentloaded", timeout=60000)
                self.page.wait_for_timeout(3500)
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
        try:
            self.page.bring_to_front()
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

    def _wait_author(self, author: str, tries: int = 8) -> bool:
        """等页面出现作者名，最多等 tries 秒，比较时忽略空白。"""
        target = "".join((author or "").split())
        if not target:
            return True
        for _ in range(max(1, tries)):
            try:
                body = self.page.evaluate("() => document.body.innerText.slice(0, 8000)")
            except Exception:
                body = ""
            if target in "".join((body or "").split()):
                return True
            self.page.wait_for_timeout(1000)
        return False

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
        target_card = None
        self._log("share: 开始 title=%r mid=%r" % ((title or "")[:30], mid))

        if mid:
            # 照「抖音AI陪看」那条路：选中就按 id 直开作品页，
            # 不在推荐流里回头找——回头找永远对不上，还会闪。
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

        self._settle_dm(target)   # 先把私信面板装好再关掉，避免转发中途弹出来

        self._log("share: 弹窗已打开 url=%s%s" % (
            (self.page.url or "")[:90], "" if mid else "（走的是按标题找卡片）"))

        # 校验：不是这条就别转
        _author = (target_card.get("author") or "").strip() if target_card else ""
        if _author and not self._wait_author(_author):
            on_target = bool(mid) and (mid in (self.page.url or ""))
            if not on_target:
                try:
                    self.page.keyboard.press("Escape")
                    self.page.wait_for_timeout(800)
                except Exception:
                    pass
                raise RuntimeError("打开的弹窗作者不是 " + _author + "，已中止（避免转错）")
            print("[share] 作者名没等到，但已经按 modal_id 直开 %s，继续" % mid)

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
        self._log("share: 作者校验 %s（弹窗里读到 @%s）" % (
            "跳过（没拿到作者名）" if not _author else "通过 " + _author, (info.get("author") or "").lstrip("@")[:20]))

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
                self._log("share: 点赞失败", e)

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
        # 转发结束了再收尾：把点出来一直挂着的多余标签（比如作者主页）关掉
        self._close_extra_pages()
        if sent is True:
            self._click_close_detail()
        return {"ok": sent is True, "sent": sent, "target": target, "row": target, "liked": liked,
                "wanted": (target_card or {}).get("title") or title or mid,
                "modal_id": mid,
                "shared_author": (self._modal_info or {}).get("author", ""),
                "shared_desc": ""}

    # ---------- 私信 ----------

    def open_message_panel(self, timeout: int = 20000) -> bool:
        """点右上角消息图标打开浮层；已在则直接返回。"""
        if self._is_busy() and not getattr(self, "_force_dm", False):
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

    def _conversation_title(self) -> str:
        """读私信面板当前打开的会话标题（聊天视图顶部）。"""
        try:
            return self.page.evaluate(r"""() => {
                const panel = document.querySelector('[data-e2e="im-dialog"]');
                if (!panel) return "";
                const cands = panel.querySelectorAll(
                    '[class*="TitleBar"], [class*="titleBar"], [class*="ChatTitle"], [class*="conversationTitle"]');
                for (const el of cands) {
                    const first = (el.innerText || "").trim().split("\n")[0].trim();
                    if (first) return first;
                }
                return "";
            }""") or ""
        except Exception:
            return ""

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
        // 本地补丁(dmseen_20261203)：已见集合存 localStorage——跟 profile 走，浏览器
        // 整个重启也在。原来存 sessionStorage 是标签页级的，桥一重启就清零，预热
        // 只盖住当时看得见的几条，稍晚渲染的历史会被当新消息重投（切换内置桥时复现）。
        try {
            const _saved = localStorage.getItem('__dy_seen_v1') || sessionStorage.getItem('__dy_seen_v1');
            if (_saved) window.__dy_seen = JSON.parse(_saved) || [];
        } catch (e) {}
        if (!Array.isArray(window.__dy_seen)) window.__dy_seen = [];
        window.__dy_seen_dirty = false;
        window.__dy_seen_saved_at = 0;
        window.__dy_trace = [];
        // 引用块按 DOM 元素去重：同一个节点只报一次，
        // 但同一视频被再次引用是新节点 → 照样上报（不能走 7 天的已读集合）
        window.__dy_qseen = window.__dy_qseen || new WeakSet();
        const isCmd = (t) => /^\/|^(切工作|切日常|当前模式|工作模式|日常模式|合并上下文|取消合并|上下文状态)$/.test(t);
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
                // 封面的签名参数（x-expires/x-signature）每次都会变，只用路径做键，
                // 才认得出一条卡片是不是之前上报过的同一张。
                let imgId = '';
                if (imgs[0]) {
                    const u = String(imgs[0]);
                    const qi = u.indexOf('?');
                    imgId = qi >= 0 ? u.slice(0, qi) : u;
                }
                const key = txt + '|' + imgId;
                const now = Date.now();
                if (isQuoteRef) {
                    // 引用块单独处理：按元素去重，绕过已读集合，
                    // 这样"同一条视频再引用一次"也能被当成新事件上报。
                    if (window.__dy_qseen.has(el)) continue;
                    window.__dy_qseen.add(el);
                    const hashes = Array.from(el.querySelectorAll('img')).map(im => {
                        const s = String(im.currentSrc || im.src || '');
                        const m = s.match(/([0-9a-f]{16,})/i);
                        return m ? m[1].toLowerCase() : '';
                    }).filter(Boolean);
                    window.__dy_events.push({
                        text: txt, isMine: false, images: imgs.slice(0, 3),
                        video_url: '', ts: now, kind: 'quote_video',
                        qimg: hashes.length ? hashes.join(',') : imgId,
                    });
                    continue;
                }
                // 同一个 DOM 节点同样的内容，只上报一次（防每 0.7 秒重复）
                if (el.__dyKey === key) continue;
                el.__dyKey = key;
                // 卡片（带图）记 7 天，纯文本记 6 小时——免得把重复的短句吞掉
                const ttl = imgs.length ? 604800000 : 21600000;
                window.__dy_seen = window.__dy_seen.filter(x => now - x.ts < (x.ttl || 21600000));
                const hit = window.__dy_seen.find(x => x.k === key);
                if (hit) {
                    hit.ts = now;
                    hit.ttl = ttl;
                }
                if (hit && !isCmd(txt)) continue;   // 命令不受限制
                if (!hit) window.__dy_seen.push({k: key, ts: now, ttl: ttl});
                if (window.__dy_seen.length > 500) window.__dy_seen.splice(0, window.__dy_seen.length - 500);
                window.__dy_seen_dirty = true;
                // 每 2 秒最多写一次，避免每轮都序列化
                if (now - (window.__dy_seen_saved_at || 0) > 2000) {
                    try {
                        localStorage.setItem('__dy_seen_v1', JSON.stringify(window.__dy_seen));
                        window.__dy_seen_saved_at = now;
                        window.__dy_seen_dirty = false;
                    } catch (e) {}
                }
                if (window.__dy_trace.length < 50) window.__dy_trace.push(txt.slice(0, 30));
                window.__dy_events.push({text: txt, isMine: isMine, images: imgs.slice(0, 3), video_url: vidUrl, ts: now});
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
                seen: (window.__dy_seen || []).length,
                pending: (window.__dy_events || []).length,
                panelOpen: !!(document.querySelector('[data-e2e="im-dialog"]')
                              && document.querySelector('[data-e2e="im-dialog"]').getClientRects().length),
                lastSeen: (window.__dy_seen || []).slice(-3),
                seenPersisted: (function(){ try { return !!(localStorage.getItem('__dy_seen_v1') || sessionStorage.getItem('__dy_seen_v1')); } catch(e) { return false; } })(),
            })""")
            state["recent_events"] = hist[-6:]
            return state
        except Exception as e:
            return {"error": str(e)[:120]}
    def dm_watch_install(self, name: str) -> bool:
        """打开会话并注入页面内监听器（捕捉每条新消息，不受虚拟列表限制）。"""
        if self._is_busy() and not getattr(self, "_force_dm", False):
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
        if self._is_busy():
            return []
        self._install_click_recorder()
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
        """发图片。source 支持本地路径、http(s) 链接、base64:// 数据。"""
        import base64
        import tempfile
        import urllib.request as _req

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
            # 用会话预览确认真的进去了
            try:
                latest = self.dm_latest(target)
                if "[图片]" in str(latest.get("text", "")):
                    return True
                log("发图后预览不是图片:", str(latest.get("text", ""))[:30])
            except Exception:
                pass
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
        self._close_popups()
        if not self.open_message_panel():
            return False
        editor = self.page.locator('div[contenteditable="true"].messageEditorinputArea').first
        if not editor.count():
            log("找不到输入框")
            return False
        editor.click()
        self.page.wait_for_timeout(400)
        self.page.keyboard.insert_text(text)
        self.page.wait_for_timeout(600)

        # 优先回车；失败再找发送按钮
        self.page.keyboard.press("Enter")
        self.page.wait_for_timeout(1200)
        sent = self.page.evaluate(r"""(text) => {
            const box = document.querySelector('[data-e2e="im-dialog"]');
            if (!box) return false;
            return (box.innerText || '').includes(text.slice(0, 12));
        }""", text)
        if not sent:
            try:
                btn = self.page.locator('button:has-text("发送"), div:has-text("发送")').last
                if btn.count():
                    btn.click(timeout=3000)
                    self.page.wait_for_timeout(1000)
                    sent = True
            except Exception as e:
                log("点发送按钮失败:", e)
        return bool(sent)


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

