"""抖音私信平台适配器。

把插件内置的 Playwright 桥（bridgepkg/service.py、bridgepkg/bridge.py）暴露的
私信能力，包装成 AstrBot 的正式平台。这样抖音私信会走完整 pipeline：人设、
历史、长期记忆、工具、主动消息，全部和 QQ 一致。

消息来源：轮询桥的 /dm/events（页面内监听的新消息，取完即清空）
消息出口：桥的 /dm/send（图片走 /dm/send_image）
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
import urllib.parse
import urllib.request

from astrbot.api import logger
from astrbot.core.message.components import Image, Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform import Platform
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.platform.register import platform_cls_map, register_platform_adapter

# 同目录公共函数（adapter 按文件路径加载，目录不一定在 sys.path 里）
# 本地补丁(sysmod_20261203)：同 main.py——按路径加载，绕开 sys.modules 缓存
import importlib.util as _ilu_s

_HERE = os.path.dirname(os.path.abspath(__file__))
# 本地补丁(pluginname_20261206)：插件名按安装目录名取，配置/数据目录都跟着它走
_PLUGIN = os.path.basename(_HERE)
_PLUGIN_CFG_NAME = _PLUGIN + "_config.json"
_PLUGIN_DATA_DIR = os.path.join(
    os.path.dirname(os.path.dirname(_HERE)), "plugin_data", _PLUGIN
)
_sp_s = os.path.join(_HERE, "douyin_control_shared.py")
_spec_s = _ilu_s.spec_from_file_location("douyin_control_shared_adapter", _sp_s)
_mod_s = _ilu_s.module_from_spec(_spec_s)
_spec_s.loader.exec_module(_mod_s)
_likes_num = _mod_s.likes_num
_norm_view = _mod_s.norm_view


DEFAULT_CONFIG = {
    "id": "douyin",
    "type": "douyin",
    "enable": True,
    "bridge_url": "http://127.0.0.1:9003",
    "target_name": "",
    "bot_user_id": "",
    "user_id": "",
    "user_name": "",
}


# 私信轮询间隔（秒）：固定 3 秒；面板没有这一项，也不从旧平台配置读取。
_POLL_SECONDS = 3


def _http_get(url: str, timeout: int = 60) -> dict:
    req = urllib.request.Request(url, headers={"X-Client": "astrbot-adapter"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _http_post(url: str, payload: dict, timeout: int = 60) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Client": "astrbot-adapter"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _image_source(comp) -> str:
    """本地补丁(imgpath_20261219)：取桥能打开的真实图片来源。

    AstrBot 的 Image.fromFileSystem 把 file 设成 file:///C:/... 地址、path 才是裸本机路径。
    优先用实际存在的 path；只有地址时也解码成本机路径。网页地址/base64/data 原样返回。
    """
    local = str(getattr(comp, "path", "") or "")
    if local and os.path.isfile(local):
        return local
    raw = str(getattr(comp, "file", "") or getattr(comp, "url", "") or "").strip()
    if raw.lower().startswith("file://"):
        try:
            parsed = urllib.parse.urlparse(raw)
            path = urllib.request.url2pathname(urllib.parse.unquote(parsed.path))
            if parsed.netloc and parsed.netloc.lower() not in ("", "localhost"):
                path = "\\\\" + parsed.netloc + path
            return path
        except Exception:
            return raw
    return raw



_CFG_CACHE = None  # (mtime, dict)
_VV_MT = {"mtime": 0.0}
_RUNTIME_CONTEXT = None  # 本地补丁(visionfollow_20270102)：主插件注入，用于跟随主对话模型


def set_runtime_context(context) -> None:
    global _RUNTIME_CONTEXT
    _RUNTIME_CONTEXT = context


def _plugin_cfg() -> dict:
    """读控制插件的配置（这样桥地址、会话名等都集中在插件面板里改）。

    每收一条私信都要问好几次，按文件修改时间缓存，避免反复读盘。
    """
    global _CFG_CACHE
    path = os.path.join(
        os.path.dirname(os.path.dirname(_HERE)),
        "config",
        _PLUGIN_CFG_NAME,
    )
    try:
        mtime = os.path.getmtime(path)
        if _CFG_CACHE and _CFG_CACHE[0] == mtime:
            return _CFG_CACHE[1]
        # utf-8-sig：AstrBot 写回的配置带 BOM，用 utf-8 会静默解析失败退回默认值
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
        _CFG_CACHE = (mtime, data)
        return data
    except Exception:
        return _CFG_CACHE[1] if _CFG_CACHE else {}


def _watch_video(
    url: str,
    view: str = "describe",
    follow_cfg: dict | None = None,
    stt_follow: dict | None = None,
) -> dict:
    """下载并看一条视频/图文，返回可读描述；失败返回空 dict。

    本地补丁(dmview_20261128)：多接一个 view，跟面板的 view_mode 走；
    look 时保留抽帧拼图/作品配图、不做画面转述。
    本地补丁(asrgate_20261203)：不再传 mode——转不转写由 videovision
    按能力自己决定（面板配了 STT 或本地 SenseVoice 可用才转写）。
    """
    try:
        if _HERE not in sys.path:
            sys.path.insert(0, _HERE)
        import time as _time

        import videovision
        try:
            # 本地补丁(vvreload_20261128)：videovision.py 改了之后重载插件也能生效
            import importlib as _il

            _mt = os.path.getmtime(videovision.__file__)
            if _VV_MT.get("mtime") != _mt:
                videovision = _il.reload(videovision)
                _VV_MT["mtime"] = _mt
        except Exception:
            pass

        _v = str(view or "describe").strip().lower()
        _want = _v in ("look", "both")
        _data_dir = os.path.join(
            os.path.dirname(os.path.dirname(_HERE)),
            "plugin_data",
            _PLUGIN,
        )
        _slot = "dm_" + str(url or "").rstrip("/").rsplit("/", 1)[-1][:24]
        _slot = "".join(c if (c.isalnum() or c in "._-") else "_" for c in _slot)
        _sheet_dir = os.path.join(
            _data_dir, "browse_frames", _time.strftime("%Y%m%d"), _slot
        )
        res = videovision.watch(
            url,
            with_asr=True,
            prompt=str(_plugin_cfg().get("vision_prompt") or "").strip(),
            keep_sheets=_want,
            sheet_dir=_sheet_dir,
            describe=(_v != "look"),
            follow_cfg=follow_cfg or {},
            stt_follow=stt_follow or {},
        )
        return {
            "text": videovision.to_text(res),
            "grid": "",
            "sheets": [str(p) for p in (res.get("sheets") or [])],
            "is_post": bool(res.get("is_post")),
            # 本地补丁(fmtalign_20261204)：title 以前在这里被丢掉，
            # 私信卡片材料的"标题："行从来没生效过。补上并按 ③ 的格式剥干净。
            "title": _mod_s.clean_title(res.get("title")),
        }
    except Exception as e:
        logger.info("[douyin-platform] 看视频失败：%s", e)
        return {}
def _bound_session() -> str:
    """本地补丁(idty_20261204)：身份统一——抖音侧消息绑定的身份 umo。

    读面板 shared_qq_umo；为空或格式不对（必须 平台:类型:会话 三段、
    类型是 FriendMessage/GroupMessage）返回空，事件保持抖音原生 umo。
    """
    u = str(_plugin_cfg().get("shared_qq_umo") or "").strip()
    # 本地补丁(a29_20261229)：校验统一到 douyin_control_shared.valid_session_str，语义不变。
    if _mod_s.valid_session_str(u):
        return u
    return ""


class DouyinMessageEvent(AstrMessageEvent):
    """抖音消息事件：发送时转成桥的 /dm/send。"""

    def __init__(self, *args, bridge=None, target_name: str = "", platform=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._bridge = bridge or ""
        self._target_name = target_name
        self._platform = platform

    async def send(self, message: MessageChain) -> None:
        # 先发图片
        try:
            logger.info("[douyin-platform] 发送链：%s", [type(c).__name__ for c in message.chain])
        except Exception:
            pass
        for comp in message.chain:
            if not isinstance(comp, Image):
                continue
            src = _image_source(comp)
            if not src or not self._bridge:
                continue
            try:
                res = await asyncio.to_thread(
                    _http_post,
                    self._bridge.rstrip("/") + "/dm/send_image",
                    {"name": self._target_name, "source": str(src)},
                )
                if not (res or {}).get("ok"):
                    logger.warning("[douyin-platform] 图片没有真正发出：%s", str(src)[:80])
            except Exception as e:
                logger.warning("[douyin-platform] 发图片失败：%s", e)

        text = "".join(
            getattr(c, "text", "") for c in message.chain if isinstance(c, Plain)
        ).strip()
        if text and self._bridge:
            for attempt in range(2):
                try:
                    res = await asyncio.to_thread(
                        _http_post,
                        self._bridge.rstrip("/") + "/dm/send",
                        {"name": self._target_name, "text": text, "wait_editor": True},
                    )
                    ok = (res or {}).get("ok")
                    if self._platform is not None:
                        self._platform._last_sent = text
                    if ok:
                        break
                    logger.warning("[douyin-platform] 第 %d 次没发出去，重试", attempt + 1)
                except Exception as e:
                    logger.warning("[douyin-platform] 发送失败（第 %d 次）：%s", attempt + 1, e)
                await asyncio.sleep(2)
        await super().send(message)

    async def send_streaming(self, generator, use_fallback: bool = False) -> None:
        """本平台不支持流式：收完所有分片后一次性发出，避免截断。"""
        buf = []
        async for chunk in generator:
            # 本地补丁(stream_20261229)：核心 yield 的是 MessageChain；收完各分片的 Plain 文字，非文本块跳过。
            comps = chunk.chain if isinstance(chunk, MessageChain) else (chunk if isinstance(chunk, list) else [chunk])
            for c in comps:
                if isinstance(c, Plain):
                    buf.append(c.text)
                elif isinstance(c, str):
                    buf.append(c)
        await self.send(MessageChain([Plain("".join(buf))]))


class DouyinPlatform(Platform):
    def __init__(self, platform_config: dict, _platform_settings: dict, event_queue: asyncio.Queue):
        super().__init__(platform_config, event_queue)
        pc = _plugin_cfg()
        cfg = dict(DEFAULT_CONFIG)
        # 从插件配置面板取值（改面板即生效，不用改平台配置）
        cfg["bridge_url"] = pc.get("bridge_url") or cfg["bridge_url"]
        cfg["target_name"] = pc.get("share_target_name") or cfg["target_name"]
        cfg["user_id"] = str(pc.get("douyin_user_id") or cfg["user_id"])
        cfg["bot_user_id"] = str(pc.get("douyin_bot_id") or cfg["bot_user_id"])
        cfg.update(platform_config or {})
        # 平台配置里只保留 id/type/enable，其余一律以插件面板为准（覆盖回去）
        cfg["bridge_url"] = pc.get("bridge_url") or cfg["bridge_url"]
        cfg["target_name"] = pc.get("share_target_name") or cfg["target_name"]
        cfg["user_id"] = str(pc.get("douyin_user_id") or cfg["user_id"])
        cfg["bot_user_id"] = str(pc.get("douyin_bot_id") or cfg["bot_user_id"])
        self.base = str(cfg.get("bridge_url") or "").rstrip("/")
        self.target_name = str(cfg.get("target_name") or "")
        self.user_id = str(cfg.get("user_id") or "")
        self.user_name = str(cfg.get("user_name") or self.target_name)
        self.bot_id = str(cfg.get("bot_user_id") or "")
        self.poll_seconds = _POLL_SECONDS

        self._meta = PlatformMetadata(
            name="douyin",
            description="抖音私信（本地 Playwright 桥）",
            id=str(cfg.get("id") or "douyin"),
            adapter_display_name="抖音私信",
            support_streaming_message=False,
            support_proactive_message=True,
        )
        self._last_sent = ""
        self._fail_count = 0
        self._recent_emit = []
        self._watching = set()
        # 启动时刻：桥会把私信面板里还挂着的旧卡片重投一遍，
        # 用它把“启动之前就存在”的消息挡掉，免得重启后重看历史视频。
        self._boot_ts = int(time.time() * 1000)
        # 本地补丁(dmseen_20261203)：已看视频卡片从磁盘恢复，插件重载/桥重启不重投
        self._seen_ids = self._seen_load()
        # 本地补丁(a40_20261229)：已看记录落盘状态（待存改动/上次写成功时刻/连续失败次数）
        self._seen_dirty = False
        self._seen_dirty_at = 0.0
        self._seen_save_fails = 0
        # 本地补丁(agginfix_20261205)：聚合缓冲回 __init__——dmseen 补丁插入时
        # 把这三行挤进了 _seen_save 尾部，普通文字私信先到就 AttributeError
        self._agg_buf = []
        self._agg_images = []
        self._agg_task = None

    # ---------- 已看视频卡片持久化（dmseen_20261203） ----------

    def _seen_path(self) -> str:
        return os.path.join(
            os.path.dirname(os.path.dirname(_HERE)),
            "plugin_data",
            _PLUGIN,
            "dm_seen.json",
        )

    def _seen_load(self) -> dict:
        try:
            with open(self._seen_path(), encoding="utf-8") as f:
                d = json.load(f)
            return dict(d) if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _seen_save(self) -> None:
        """节流落盘：成功保存后 60 秒内不重写；失败的待存改动下轮继续重试。"""
        # 本地补丁(a40_20261229)：旧实现先记节流时间再写盘、失败吞掉仍算 60 秒；
        # 现在只在写盘成功后更新时间戳并清 dirty，失败只记日志不抛。
        if not getattr(self, "_seen_dirty", False):
            return
        now = time.time()
        if getattr(self, "_seen_dirty_at", 0) > now - 60:
            return
        self._seen_write(now)

    def _seen_write(self, now: float) -> bool:
        """原子写盘：同目录临时文件写完 fsync 后 os.replace；失败清临时文件、保留 dirty。"""
        tmp = None
        try:
            path = self._seen_path()
            folder = os.path.dirname(path)
            os.makedirs(folder, exist_ok=True)
            fd, tmp = tempfile.mkstemp(
                prefix=".dm_seen.", suffix=".tmp", dir=folder
            )
            try:
                f = os.fdopen(fd, "w", encoding="utf-8")
            except Exception:
                os.close(fd)
                raise
            with f:
                json.dump(self._seen_ids, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            tmp = None
            self._seen_dirty_at = now
            self._seen_dirty = False
            self._seen_save_fails = 0
            return True
        except Exception as e:
            fails = getattr(self, "_seen_save_fails", 0) + 1
            self._seen_save_fails = fails
            # 清掉旧的成功时间戳：失败的待存改动下一轮（即使不到 60 秒）立刻重试
            self._seen_dirty_at = 0.0
            # 第一次及每 20 次失败记一条 warning，磁盘持续坏时不刷屏
            if fails == 1 or fails % 20 == 0:
                logger.warning(
                    "[douyin-platform] 已看视频记录落盘失败（第 %d 次，保留待存下轮重试）：%s",
                    fails,
                    e,
                )
            return False
        finally:
            # 只清理本次创建、尚未成功替换的临时文件；旧 dm_seen.json 保持原样
            if tmp:
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def _seen_flush(self) -> None:
        """退出/停止前补存：忽略 60 秒节流，有待存改动就立即写一次。"""
        if not getattr(self, "_seen_dirty", False):
            return
        self._seen_write(time.time())

    async def terminate(self) -> None:
        # 本地补丁(a40_20261229)：平台停止/核心退出时先补存已看视频记录
        self._seen_flush()
        await super().terminate()

    def meta(self) -> PlatformMetadata:
        return self._meta

    # ---------- 运行 ----------

    def _acquire_poll_lock(self) -> bool:
        """同一台机器只允许一个进程轮询桥，避免两个核心重复回复。"""
        try:
            import ctypes

            k32 = ctypes.windll.kernel32
            self._mutex = k32.CreateMutexW(None, False, "Global\\astrbot_douyin_poll")
            if k32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
                return False
            return True
        except Exception:
            return True

    async def run(self):
        if not self._acquire_poll_lock():
            logger.warning(
                "[douyin-platform] 已有另一个进程在轮询，本进程待命并每 30 秒重试"
                "（实例 id=%s 来源=%s）",
                id(self) & 0xFFFFF,
                getattr(self, "_birth", "unknown"),
            )
            acquired = False
            for _ in range(120):
                await asyncio.sleep(30)
                if self._acquire_poll_lock():
                    acquired = True
                    logger.info("[douyin-platform] 原进程已退出，本进程接管轮询")
                    break
            if not acquired:
                logger.warning("[douyin-platform] 等待接管超时，放弃轮询")
                return
        logger.info(
            "[douyin-platform] 启动，目标会话=%s，轮询=%ss（页面内监听）实例 id=%s 来源=%s",
            self.target_name,
            self.poll_seconds,
            id(self) & 0xFFFFF,
            getattr(self, "_birth", "unknown"),
        )
        while True:
            # 本地补丁(a40_20261229)：每轮尝试落盘待存改动；无改动或 60 秒窗口未到不写盘
            self._seen_save()
            try:
                # 正常 3 秒一轮；连续失败时退避，避免刷屏
                wait = self.poll_seconds if self._fail_count == 0 else min(
                    60, self.poll_seconds * (2 ** min(self._fail_count - 1, 5))
                )
                await asyncio.sleep(wait)
                events = await asyncio.to_thread(self._fetch_events)
                # 丢弃过期积压：只处理最近 3 分钟的消息；一次最多处理最后 5 条
                if events:
                    import time as _tt

                    now_ms = _tt.time() * 1000
                    fresh = []
                    dropped = 0
                    for ev in events:
                        ts = ev.get("ts") or 0
                        try:
                            ts = float(ts)
                        except Exception:
                            ts = 0
                        if ts and now_ms - ts > 180000:
                            dropped += 1
                            continue
                        fresh.append(ev)
                    if dropped:
                        logger.info("[douyin-platform] 丢弃 %d 条过期积压消息", dropped)
                    if len(fresh) > 8:
                        logger.warning(
                            "[douyin-platform] 一次积压 %d 条，只处理最后 5 条", len(fresh)
                        )
                        fresh = fresh[-5:]
                    events = fresh
                import time as _t

                now_ts = _t.time()
                self._recent_emit = [
                    x for x in getattr(self, "_recent_emit", []) if now_ts - x < 60
                ]
                if len(self._recent_emit) >= 6:
                    logger.warning(
                        "[douyin-platform] 一分钟内连续收到 6 条，疑似循环，暂停 5 分钟"
                    )
                    self._recent_emit = []
                    await asyncio.sleep(300)
                if self._fail_count:
                    logger.info("[douyin-platform] 桥已恢复（之前失败 %d 次）", self._fail_count)
                    self._fail_count = 0

                # 先看这一批里有没有视频/转发评论卡片：有就先关闸。卡片取 id 要 6 秒左右，
                # 排在它前面的文字 4 秒到点就会先投出去（就是"话没并进视频"的那种情况）。
                self._batch_pre_hold = False
                self._watch_in_batch = False
                if not getattr(self, "_holding", False):
                    for _ev in events:
                        if _ev.get("isMine"):
                            continue
                        _t = str(_ev.get("text") or "")
                        if _t.startswith(("［视频］", "[视频]")) or (
                            "来自视频" in _t or "来自图文" in _t
                        ):
                            self._batch_pre_hold = True
                            self._holding = True
                            break
                for _ev_idx, ev in enumerate(events):
                    text = str(ev.get("text") or "").strip()
                    images = ev.get("images") or []
                    if not text and not images:
                        continue
                    if ev.get("isMine"):
                        continue  # 她自己发的，不回
                    try:
                        ets = int(ev.get("ts") or 0)
                    except Exception:
                        ets = 0
                    if ets and ets < self._boot_ts:
                        logger.info(
                            "[douyin-platform] 启动前的旧消息，跳过：%s",
                            (text or "（图片）")[:20],
                        )
                        continue
                    if text and text == self._last_sent:
                        continue
                    if str(ev.get("kind") or "") == "quote_video":
                        # 引用的视频：点开取一次标题（桥里静音、10 分钟内同一句不重复点）
                        _qtitle = await self._quote_video_title(
                            str(ev.get("qimg") or "")
                        )
                        _qmsg = (
                            f"（他引用了你转的一条视频：《{_qtitle}》）"
                            if _qtitle
                            else "（他引用了你转的一条视频，标题没取到）"
                        )
                        self._recent_emit.append(now_ts)
                        self._flush_now()
                        self._emit(self._tag(_qmsg))
                        continue
                    now_seen = time.time()
                    video_url = str(ev.get("video_url") or "").strip()
                    is_share = text.startswith("［视频］") or text.startswith("[视频]")
                    _note = ""
                    # 转发评论：卡片里没有视频 ID，点开它取（与点开转发卡片同一路子）。
                    # 取到后只做两件事——填 video_url、让 is_share 成立；
                    # 后面的开关判断、24 小时去重、_seen_ids 落盘、观看投递，
                    # 全部复用"转来的视频"那条分支，不另起一套。
                    if not is_share and ("来自视频" in text or "来自图文" in text):
                        # 同一张卡片会先按占位、后按真实内容各上报一次；重复的那次
                        # 不要再点开浮层（点了就是"浮层被重新点一下"）
                        _sig = ""
                        for _sep in ("来自视频", "来自图文"):
                            if _sep in text:
                                _sig = text.split(_sep, 1)[1].strip()[:40]
                                break
                        _last_sig, _last_at = getattr(
                            self, "_last_ccard", ("", 0.0)
                        )
                        if _sig and _sig == _last_sig and now_seen - _last_at < 120:
                            logger.info(
                                "[douyin-platform] 同一张评论卡片重复上报，跳过：%s",
                                _sig[:20],
                            )
                            continue
                        try:
                            _cdata = await asyncio.to_thread(
                                _http_get,
                                self.base
                                + "/dm/comment_id?name="
                                + urllib.parse.quote(self.target_name),
                                timeout=150,
                            )
                            _cmid = str((_cdata or {}).get("modal_id") or "")
                            _card_text = str((_cdata or {}).get("text") or "")
                        except Exception as e:
                            _cmid = ""
                            logger.info("[douyin-platform] 取评论所属视频失败：%s", e)
                        if _cmid:
                            self._last_ccard = (_sig, now_seen)
                            video_url = "https://www.douyin.com/video/" + _cmid
                            is_share = True
                            _src = _card_text or text
                            if "的评论" in _src:
                                _note = _src.split("的评论", 1)[1]
                                for _sep in ("来自视频", "来自图文"):
                                    if _sep in _note:
                                        _note = _note.split(_sep, 1)[0]
                                        break
                                _note = _note.strip()
                                if _note == "当前评论不可见":
                                    _note = ""
                        else:
                            logger.info(
                                "[douyin-platform] 转发评论没解析出视频，按普通消息处理"
                            )
                    if is_share and not video_url and _plugin_cfg().get("auto_watch_shares", True):
                        # 卡片里没有链接，点开解析一下视频 ID
                        # 本地补丁(vcard_dedupe_20261205)：点之前先按「文本+封面路径」去重。
                        # 桥偶尔会把同一张卡片报两遍，去掉查询串后的封面路径一样就是同一张，
                        # 同一作者的两条不同视频封面不同，不会被误吞。
                        _vkey = text
                        if images:
                            _vkey += "|" + str(images[0]).split("?")[0]
                        _vlast_key, _vlast_at = getattr(self, "_last_vcard", ("", 0.0))
                        if _vkey == _vlast_key and now_seen - _vlast_at < 30:
                            logger.info(
                                "[douyin-platform] 同一张视频卡片重复上报，跳过点击：%s",
                                text[:20],
                            )
                            continue
                        author = text.replace("［视频］", "").replace("[视频]", "").strip()
                        try:
                            data = await asyncio.to_thread(
                                _http_get,
                                self.base + "/dm/card_id?name=" + urllib.parse.quote(self.target_name) + "&author=" + urllib.parse.quote(author),
                                timeout=120,
                            )
                            video_url = "https://www.douyin.com/video/" + str(
                                data.get("modal_id") or ""
                            ) if data.get("modal_id") else ""
                            if video_url:
                                self._last_vcard = (_vkey, now_seen)
                        except Exception as e:
                            logger.info("[douyin-platform] 解析卡片失败：%s", e)
                    if is_share and video_url and _plugin_cfg().get("auto_watch_shares", True):
                        # 按视频 ID 去重：同一作者的不同视频也能正常收到
                        mid = video_url.rstrip("/").split("/")[-1].split("?")[0]
                        last = self._seen_ids.get(mid, 0)
                        # 24 小时内同一视频只处理一次（桥那边偶尔会重投旧卡片）
                        if mid and now_seen - last < 86400:
                            logger.info("[douyin-platform] 同一条视频，跳过：%s", mid)
                            continue
                        if mid:
                            self._seen_ids[mid] = now_seen
                            if len(self._seen_ids) > 500:
                                self._seen_ids = {
                                    k: v for k, v in self._seen_ids.items()
                                    if v > now_seen - 172800
                                }
                            self._seen_dirty = True
                            self._seen_save()
                        if video_url not in self._watching:
                            self._watching.add(video_url)
                            self._watch_in_batch = True
                            # 先关闸：缓冲里还没投出去的文字也一起等，
                            # 否则"文字比视频卡片早到一两秒"时会先回文字
                            self._holding = True
                            asyncio.create_task(
                                self._emit_after_watch(
                                    text, video_url, images, note=_note
                                )
                            )
                        continue
                    # 普通消息里带了抖音链接：当成作品看待（图文作品只能靠链接）
                    if not is_share and text and ("douyin.com" in text or "v.douyin" in text):
                        import re as _re

                        mlink = _re.search(r"https?://[^\s，。！？、）]+", text)
                        if mlink:
                            link = mlink.group(0)
                            try:
                                info = await asyncio.to_thread(
                                    _http_get,
                                    self.base + "/resolve_link?url=" + urllib.parse.quote(link),
                                    timeout=120,
                                )
                                mid = str((info or {}).get("modal_id") or "")
                                if mid:
                                    self._recent_emit.append(now_ts)
                                    self._flush_now()  # 先投已缓冲的文字，再排视频
                                    asyncio.create_task(
                                        self._emit_after_watch(
                                            text, f"https://www.douyin.com/video/{mid}", []
                                        )
                                    )
                            except Exception as e:
                                logger.info("[douyin-platform] 链接解析失败：%s", e)

                    if is_share:
                        images = []  # 卡片封面是签名链接，转给 pipeline 会 403
                        author = text.replace("［视频］", "").replace("[视频]", "").strip()
                        # 本地补丁(cardhead_20261204)：头统一成【收到转发】，不再区分视频/图文
                        text = "【收到转发】（他转来一条抖音）"
                        if video_url:
                            text = text + " " + video_url
                        else:
                            text = text + (
                                "\n\n（这条视频没解析出来，只有作者名："
                                + (author or "某人")
                                + "。直接跟他说没收到画面，"
                                "别猜内容，也别去跑代码——你没有执行权限。）"
                            )
                    # 命令类消息不参与聚合：立即投递，避免两条命令被并成一行
                    if self._is_command(text):
                        self._flush_now()
                        self._recent_emit.append(now_ts)
                        self._emit(self._tag(text), images)
                        continue
                    # 视频还在分析：先攒着，不投给她（否则她会先回文字、后回视频）
                    if getattr(self, "_holding", False):
                        self._agg_buf.append(text)
                        self._agg_images = list(
                            dict.fromkeys(list(self._agg_images or []) + list(images or []))
                        )
                        if self._agg_task and not self._agg_task.done():
                            self._agg_task.cancel()
                        self._agg_task = None
                        logger.info(
                            "[douyin-platform] 视频分析中，先攒着这句：%s", text[:30]
                        )
                        continue
                    # 普通文本：先进缓冲，4 秒内连发的合并成一条
                    self._agg_buf.append(text)
                    self._agg_images = list(
                        dict.fromkeys(list(self._agg_images or []) + list(images or []))
                    )
                    if self._agg_task and not self._agg_task.done():
                        self._agg_task.cancel()
                    self._agg_task = asyncio.create_task(self._flush_agg())
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._fail_count += 1
                # 只在第 1 次和每 20 次记一条，避免桥挂掉时刷屏
                if self._fail_count == 1 or self._fail_count % 20 == 0:
                    logger.warning(
                        "[douyin-platform] 连接桥失败（第 %d 次，已退避重试）：%s",
                        self._fail_count,
                        e,
                    )
            finally:
                # 这一批没真的排上观看（取不到 id / 被去重 / 抛错）：放开闸门，
                # 把攒着的文字照常投出去，不能一直卡着
                if getattr(self, "_batch_pre_hold", False) and not getattr(
                    self, "_watch_in_batch", False
                ):
                    self._holding = False
                    try:
                        self._flush_now()
                    except Exception:
                        pass
                self._batch_pre_hold = False
                self._watch_in_batch = False

    COMMAND_WORDS = ("切工作", "切日常", "当前模式", "工作模式", "日常模式",
                     "合并上下文", "上下文状态")

    def _is_command(self, text: str) -> bool:
        import re as _re

        s = str(text or "").strip()
        s = _re.sub(r"^(?:\[图片\]|\[视频\]|【[^】]*】)+", "", s).strip()
        if s.startswith("/"):
            return True
        return s in self.COMMAND_WORDS

    def _tag(self, text: str) -> str:
        """给抖音侧消息加平台标记；命令原样放行。

        本地补丁(cardhead_20261204)：转发卡片材料自带【收到转发】头，不再套【抖音】。
        """
        s = str(text or "")
        stripped = s.strip()
        if (
            not stripped
            or stripped.startswith("/")
            or stripped.startswith("【抖音】")
            or stripped.startswith("【收到转发】")
        ):
            return s
        if stripped in ("切工作", "切日常", "当前模式", "工作模式", "日常模式"):
            return s
        return "【抖音】" + s

    async def _flush_agg(self) -> None:
        """等 4 秒没有新消息，就把缓冲里的几条合成一条投给 pipeline。"""
        try:
            await asyncio.sleep(4)
        except asyncio.CancelledError:
            return
        self._flush_now()

    async def _quote_video_title(self, qimg: str = "") -> str:
        """点开被引用的那条视频取标题；不做缓存（缓存会把错标题重复十分钟）。"""
        title = ""
        logger.info(
            "[douyin-platform] 取引用视频标题：qimg=%s", (qimg or "")[:60] or "（空）"
        )
        try:
            data = await asyncio.to_thread(
                _http_get,
                self.base
                + "/dm/quote_title?name="
                + urllib.parse.quote(self.target_name)
                + "&qimg="
                + urllib.parse.quote(qimg or ""),
                timeout=150,
            )
            title = str((data or {}).get("title") or "").strip()
            if not title:
                logger.info("[douyin-platform] 引用视频标题没取到")
        except Exception as e:
            logger.info("[douyin-platform] 取引用视频标题失败：%s", e)
        return title

    def _take_pending_text(self) -> str:
        """取走还没投出去的文字缓冲，交给视频事件合并成一条。"""
        if not self._agg_buf:
            return ""
        merged = " ".join(x for x in self._agg_buf if x).strip()
        self._agg_buf = []
        self._agg_images = []
        if self._agg_task and not self._agg_task.done():
            self._agg_task.cancel()
        self._agg_task = None
        return merged

    def _flush_now(self) -> None:
        """立刻把缓冲里的文字投出去；视频分析期间不投，留给视频事件合并。"""
        if getattr(self, "_holding", False):
            if self._agg_buf:
                logger.info(
                    "[douyin-platform] 视频分析中，flush 被拦下，文字继续攒着"
                )
            return
        if not self._agg_buf:
            return
        merged = " ".join(x for x in self._agg_buf if x).strip()
        images = getattr(self, "_agg_images", []) or []
        self._agg_buf = []
        self._agg_images = []
        if not merged and not images:
            return
        import time as _t

        self._recent_emit = [x for x in getattr(self, "_recent_emit", []) if _t.time() - x < 60]
        self._recent_emit.append(_t.time())
        logger.info("[douyin-platform] 合并发送：%s", merged[:40])
        self._emit(self._tag(merged), images)

    async def _emit_after_watch(
        self, text: str, video_url: str, images: list, note: str = ""
    ) -> None:
        """收到视频后的自动观看计入旧任务；等通知本轮结束再开始，观看期间不让通知进入。"""
        gate = _mod_s.get_notice_gate()
        await gate.enter_work()
        try:
            await self._emit_after_watch_locked(text, video_url, images, note=note)
        finally:
            await gate.leave_work()

    async def _emit_after_watch_locked(
        self, text: str, video_url: str, images: list, note: str = ""
    ) -> None:
        """看完视频再发事件（后台跑，不阻塞轮询）。"""
        try:
            author = text.replace("［视频］", "").replace("[视频]", "").strip()
            # 本地补丁(cardhead_20261204)：头统一成【收到转发】
            text = "【收到转发】（他转来一条抖音）"
            pc = _plugin_cfg()
            view = _norm_view(pc.get("view_mode"))
            # 本地补丁(visionfollow_20270102)：首选模型留空时跟随主对话；私信适配器
            # 用主插件注入的同一上下文解析，把 provider 对象和主循环交给工作线程。
            follow_cfg = {}
            _umo = ""
            # 本地补丁(vvimport_20270103)：读取主对话视觉模型/默认云端转写前先让
            # 同目录 videovision 可导入；不能只等后面 _watch_video 才补 sys.path，
            # 否则新进程首次私信自动观看时这两次读取都会 ModuleNotFoundError。
            if _HERE not in sys.path:
                sys.path.insert(0, _HERE)
            try:
                import videovision as _vv

                _umo = _bound_session() or (
                    "douyin:FriendMessage:%s" % str(self.user_id or "")
                )
                follow_cfg = await _vv.follow_main_cfg(_RUNTIME_CONTEXT, _umo)
            except Exception as e:
                logger.info("[douyin-platform] 解析主对话视觉模型失败：%s: %s", type(e).__name__, e)
            # 本地补丁(sttcloud_20270102)：转写模型留空时，取 AstrBot 已启用的云端语音转写服务商。
            stt_follow = {}
            try:
                import videovision as _vv_stt

                stt_follow = await _vv_stt.follow_stt_cfg(_RUNTIME_CONTEXT, _umo)
            except Exception as e:
                logger.info("[douyin-platform] 解析默认云端音频转写失败：%s: %s", type(e).__name__, e)
            if view == "describe":
                try:
                    import videovision as _vv

                    if not _vv._describe_ready(follow_cfg):
                        view = "look"
                except Exception:
                    pass
            logger.info("[douyin-platform] 收到视频，后台观看：%s", video_url[:60])
            try:
                info = await asyncio.wait_for(
                    asyncio.to_thread(
                        _watch_video,
                        video_url,
                        view,
                        follow_cfg,
                        stt_follow,
                    ),
                    timeout=240,
                )
            except asyncio.TimeoutError:
                logger.info("[douyin-platform] 看视频超时（240 秒），当没看成处理")
                info = {}
            picked_list: list[str] = []
            _sheets = [
                p for p in ((info or {}).get("sheets") or []) if os.path.isfile(p)
            ]
            try:
                _cap = int(pc.get("browse_material_max_images") or 0)
            except Exception:
                _cap = 0
            if _cap > 0:
                _sheets = _sheets[:_cap]
            _img: list[str] = []
            try:
                mid = video_url.rstrip("/").split("/")[-1].split("?")[0]
                # 本地补丁(a34_20261229)：请求数只读一次，URL 与日志共用 want。
                _want_raw = max(1, int(pc.get("comments_fetch_count") or 20))
                cdata = await asyncio.to_thread(
                    _http_get,
                    self.base + "/comments_by_id?modal_id=" + urllib.parse.quote(mid) + "&n=" + str(_want_raw),
                    timeout=180,
                )
                items = (cdata or {}).get("items") or []
                if not items:
                    # 详情页刚打开时评论区经常还没加载，等两秒再要一次
                    await asyncio.sleep(2)
                    cdata = await asyncio.to_thread(
                        _http_get,
                        self.base + "/comments_by_id?modal_id=" + urllib.parse.quote(mid) + "&n=" + str(_want_raw),
                        timeout=180,
                    )
                    items = (cdata or {}).get("items") or []
                # 本地补丁(hotcount_20261203)：抓/投条数进面板（comments_fetch_count / comments_hot_count）
                # 本地补丁(a34_20261229)：日志按实际设置打印；hot 先算，日志与选评共用同一份值。
                try:
                    hot = int(pc.get("comments_hot_count") or 0)
                except Exception:
                    hot = 5
                hot_desc = f"前 {hot} 条" if hot > 0 else f"全部（设置 {hot}，0=全量）"
                logger.info(
                    "[douyin-platform] 评论取到 %d 条（要 %d 条，投热评%s）",
                    len(items),
                    _want_raw,
                    hot_desc,
                )
                ranked = sorted(items, key=lambda c: _likes_num(c.get("likes")), reverse=True)
                picked_list = [
                    str(c.get("text", "")) for c in (ranked if hot <= 0 else ranked[:hot])
                    if c.get("text")
                ]
                logger.info(
                    "[douyin-platform] 投热评 %d 条（共抓到 %d 条）",
                    len(picked_list),
                    len(items),
                )
            except Exception as e:
                logger.info("[douyin-platform] 抓评论失败：%s", e)

            asr = ""  # 本地补丁(asrlook_20261208)：look 重建 text 时也要用
            if info and info.get("text"):
                raw = str(info["text"])
                desc_chunks: list[str] = []
                asr_chunks: list[str] = []
                cur = "d"
                for line in raw.splitlines():
                    s = line.strip()
                    if not s:
                        continue
                    if s.startswith("【台词】"):
                        cur = "a"
                        asr_chunks.append(s.split("】", 1)[-1].strip())
                        continue
                    if s.startswith(("【画面】", "【视频内容】")):
                        cur = "d"
                        desc_chunks.append(s.split("】", 1)[-1].strip())
                        continue
                    (asr_chunks if cur == "a" else desc_chunks).append(s)
                desc = " ".join(x for x in desc_chunks if x).strip()
                asr = " ".join(x for x in asr_chunks if x).strip()
                title_line = str(info.get("title") or "").strip()
                if title_line:
                    text = text + "\n标题：" + title_line[:60]
                text = text + "\n视频内容：" + (desc or raw[:500])
                if note:
                    text = text + "\n他转的评论：" + note[:200]
                if asr:
                    text = text + "\n音频的文字：" + asr
            else:
                text = text + (
                    "\n\n（这次只拿到标题，没有画面和声音。"
                    "别猜内容，也别跑代码，直接说没收到画面就行。）"
                )
            # 本地补丁(cardhead_20261204)：内容行标签不再换——图文也用"视频内容：",
            # 和自主刷（③）的格式完全一致。
            # 本地补丁(dmview_20261128)：look 模式不转述，直接把图给她
            if view in ("look", "both") and _sheets:
                _is_post = bool((info or {}).get("is_post"))
                _head = "【收到转发】（他转来一条抖音）"
                _parts = [_head]
                _tl = str((info or {}).get("title") or "").strip()
                if _tl:
                    _parts.append("标题：" + _tl[:60])
                # 本地补丁(fmtalign_20261204)：look 措辞逐字对齐自主刷（③）
                if _is_post:
                    _parts.append(
                        "图文内容：（这轮不转述，直接看下面 %d 张宫格图，配图按 2×2 拼好，"
                        "每张从左到右、从上到下）" % len(_sheets)
                    )
                else:
                    _parts.append(
                        "视频内容：（这轮不转述，直接看下面 %d 张抽帧拼图，"
                        "每张按时间顺序从左到右、从上到下）" % len(_sheets)
                    )
                if note:
                    # look 模式不转述，但"他转的评论"必须留着——否则她不知道转的是哪条评论
                    _parts.append("他转的评论：" + note[:200])
                # 本地补丁(asrlook_20261208)：look 模式重建 text 时把台词也带上
                if asr:
                    _parts.append("音频的文字：" + asr)
                text = "\n".join(_parts)
                _img = list(_sheets)
            # 评论区已经在上一步取过了，这里只负责拼出来。
            # 本地补丁(fmtalign_20261204)：热评格式对齐自主刷（③）——编号列表、
            # 每条截 80 字，不再平铺。
            if picked_list:
                text = text + "\n热评："
                for _n, _c in enumerate(picked_list, 1):
                    text = text + "\n {}. {}".format(_n, str(_c)[:80])
            # 本地补丁(comment_voice_20261226)：视频和图文都按点评后顺手说话，不要求总结或照搬评论区。
            text = text + (
                "\n（回他时随手一句就行，可以敷衍，不用夸也不用总结；"
                "挑一个点说，别把视频和评论都讲一遍，可以学学评论区的说话方式，尽量随口一句话搞定。\n"
                "如果看见有趣的玩梗方式，用记忆插件记一笔）"
            )
        except Exception as e:
            logger.info("[douyin-platform] 看视频失败：%s", e)
            text = text + (
                "\n\n（这次只拿到标题，没有画面和声音。"
                "别猜内容，也别跑代码，直接说没收到画面就行。）"
            )
        finally:
            # 本地补丁(feedend_20270103)：所有进入自动观看收尾的私信路径统一回推荐流。
            # 普通文字里的抖音链接只经桥 HTTP 解析，根本没开作品浮层，这样收尾也安全；
            # 页面由桥按当前地址判断是否关闭作品页/浮层、是否回首页。先保持 _holding，
            # 避免等待收尾时攒下的话被提前发出去。
            try:
                fed = await asyncio.to_thread(
                    _http_get,
                    self.base.rstrip("/") + "/back_feed",
                    timeout=10,
                )
                if (fed or {}).get("ok"):
                    logger.info(
                        "[douyin-platform] 自动观看结束，已回推荐流：%s",
                        str((fed or {}).get("url") or "")[:100],
                    )
                else:
                    logger.info("[douyin-platform] 自动观看结束，没回到推荐流：%s", fed)
            except Exception as e:
                logger.info("[douyin-platform] 自动观看结束回推荐流失败：%s", e)
            finally:
                self._watching.discard(video_url)
                self._holding = False
        try:
            held = self._take_pending_text()
        except Exception:
            held = ""
        if held:
            text = text + "\n（他刚才还说了：" + held + "，一并回应，别拆成两条。）"
            logger.info("[douyin-platform] 合并视频期间攒下的文字：%s", held[:30])
        # 分享卡片的封面是签名链接，会过期；内容已经从视频里拿到了，不必再带图
        self._emit(self._tag(text), _img)

    def _fetch_events(self) -> list:
        url = f"{self.base}/dm/events?name={urllib.parse.quote(self.target_name)}"
        data = _http_get(url, timeout=90)
        return data.get("items") or []

    def _emit(self, text: str, images: list | None = None) -> None:
        msg = AstrBotMessage()
        msg.type = MessageType.FRIEND_MESSAGE
        msg.self_id = self.bot_id
        msg.session_id = self.user_id
        msg.message_id = str(int(time.time() * 1000))
        msg.group = None
        msg.sender = MessageMember(user_id=self.user_id, nickname=self.user_name)
        chain = []
        # 本地补丁(dmview_20261128)：文字在前、图片在后；本地拼图走 fromFileSystem
        if text:
            chain.append(Plain(text))
        for url in (images or []):
            try:
                _u = str(url)
                if os.path.isfile(_u):
                    chain.append(Image.fromFileSystem(_u))
                else:
                    chain.append(Image.fromURL(_u))
            except Exception:
                pass
        msg.message = chain or [Plain("")]
        msg.message_str = text or "[图片]"
        msg.raw_message = text
        msg.timestamp = int(time.time())

        event = DouyinMessageEvent(
            message_str=msg.message_str,
            message_obj=msg,
            platform_meta=self._meta,
            session_id=self.user_id,
            bridge=self.base,
            target_name=self.target_name,
            platform=self,
        )
        # 本地补丁(idty_20261204)：身份统一——配了 shared_qq_umo 就让抖音事件
        # 生来带着那个身份进对话（同一 umo → 同一对话，核心五处归属校验
        # 只比 umo 字符串，天然全过，不再依赖核心补丁）。
        try:
            _bound = _bound_session()
            if _bound:
                event.unified_msg_origin = _bound
        except Exception as e:
            logger.warning(
                "[douyin-platform] 身份统一覆写失败（本条保持抖音原生 umo）：%s", e
            )
        self.commit_event(event)
        logger.info("[douyin-platform] 收到私信：%s（图片 %d）", (text or "[图片]")[:30], len(images or []))

    # ---------- 发送 ----------

    async def send_by_session(self, session, message_chain: MessageChain) -> None:
        # 图片也走这里（AstrBot 发媒体时可能不经 event.send）
        for comp in message_chain.chain:
            if not isinstance(comp, Image):
                continue
            src = _image_source(comp)
            if not src:
                continue
            try:
                res = await asyncio.to_thread(
                    _http_post,
                    self.base + "/dm/send_image",
                    {"name": self.target_name, "source": str(src)},
                )
                if (res or {}).get("ok"):
                    logger.info("[douyin-platform] 主动发送图片成功")
                else:
                    logger.warning("[douyin-platform] 主动发图片未成功：%s", str(src)[:80])
            except Exception as e:
                logger.warning("[douyin-platform] 主动发图片失败：%s", e)

        text = "".join(
            getattr(c, "text", "") for c in message_chain.chain if isinstance(c, Plain)
        ).strip()
        if text:
            try:
                await asyncio.to_thread(
                    _http_post,
                    self.base + "/dm/send",
                    {"name": self.target_name, "text": text},
                )
                self._last_sent = text
                logger.info("[douyin-platform] 补发消息：%s", text[:30])
            except Exception as e:
                logger.warning("[douyin-platform] 主动发送失败：%s", e)
        await super().send_by_session(session, message_chain)

# 注册平台适配器（重载插件时避免重复注册）
if "douyin" not in platform_cls_map:
    try:
        register_platform_adapter(
            "douyin",
            "抖音私信（本地 Playwright 桥）",
            default_config_tmpl=DEFAULT_CONFIG,
            adapter_display_name="抖音私信",
            support_streaming_message=False,
        )(DouyinPlatform)
        logger.info("[douyin-platform] 平台适配器已注册")
    except Exception as e:
        logger.warning("[douyin-platform] 适配器注册失败：%s", e)
