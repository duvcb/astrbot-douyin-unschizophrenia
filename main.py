"""抖音自主行为控制插件。

只负责三件事：
1. 保存你在 WebUI 里设置的参数（20+ 项，全中文）
2. 维护当日用量账本（条数、分享、点赞、token）
3. 提供闸门判断（能不能刷 / 能不能分享 / 能不能点赞）

不含刷视频实现；抖音桥服务建好后调用本插件暴露的判断即可。
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
from datetime import datetime

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.event.filter import PermissionType
from astrbot.api.star import Context, Star, register
from astrbot.core.star.star_tools import StarTools

# 同目录公共函数（main 与 adapter 各自加载，只能靠路径导入）
# 本地补丁(sysmod_20261203)：普通 import 的模块会留在 sys.modules 缓存里，
# 插件重载不清缓存——改版后 import 到旧对象，报 ImportError。改用 importlib
# 按路径加载 + 唯一模块名（与下方 adapter 的加载方式同一套）。
import importlib.util as _ilu_s

_HERE = os.path.dirname(os.path.abspath(__file__))
_sp_s = os.path.join(_HERE, "douyin_control_shared.py")
_spec_s = _ilu_s.spec_from_file_location("douyin_control_shared_main", _sp_s)
_mod_s = _ilu_s.module_from_spec(_spec_s)
_spec_s.loader.exec_module(_mod_s)
_likes_num = _mod_s.likes_num
_norm_view = _mod_s.norm_view


_ADAPTER_MODULE = None

# 加载同目录的平台适配器：插件加载时注册 douyin 平台（合并后不再需要独立插件）
try:
    import importlib.util as _ilu
    import os as _os

    _ap = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "adapter.py")
    if _os.path.isfile(_ap):
        _spec = _ilu.spec_from_file_location(
            "douyin_control_adapter", _ap
        )
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        _ADAPTER_MODULE = _mod
        logger.info("[douyin] 平台适配器子模块已加载")
except Exception as _e:
    logger.warning("[douyin] 平台适配器加载失败：%s", _e)

# 加载同目录的共享上下文子模块（QQ 打标 + QQ/抖音共用一份对话）
_SC_MODULE = None
try:
    import importlib.util as _ilu2

    _sp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shared_context.py")
    if os.path.isfile(_sp):
        _spec2 = _ilu2.spec_from_file_location(
            "douyin_control_sharedctx", _sp
        )
        _m2 = _ilu2.module_from_spec(_spec2)
        _spec2.loader.exec_module(_m2)
        _SC_MODULE = _m2
        logger.info("[douyin] 共享上下文子模块已加载")
except Exception as _e2:
    logger.warning("[douyin] 共享上下文子模块加载失败：%s", _e2)

# 加载同目录的历史清理子模块（压缩抖音材料 / 清图片路径）
_CL_MODULE = None
try:
    _sp3 = os.path.join(os.path.dirname(os.path.abspath(__file__)), "douyin_cleanup.py")
    if os.path.isfile(_sp3):
        _spec3 = _ilu2.spec_from_file_location(
            "douyin_control_cleanup", _sp3
        )
        _m3 = _ilu2.module_from_spec(_spec3)
        _spec3.loader.exec_module(_m3)
        _CL_MODULE = _m3
        logger.info("[douyin] 历史清理子模块已加载")
except Exception as _e3:
    logger.warning("[douyin] 历史清理子模块加载失败：%s", _e3)

_VV_MT = {"mtime": 0.0}

# 本地补丁(pluginname_20261206)：插件名按安装目录名取，不写死——
# 注册名、StarTools 数据目录、配置文件都跟着它走；打包版目录是
# astrbot_douyin_unschizophrenia，本地开发是 astrbot_plugin_douyin_control。
PLUGIN_NAME = os.path.basename(os.path.dirname(os.path.abspath(__file__)))
VERSION = "1.3.2"

DEFAULTS = {
    "comment_share_enabled": True,
    "daily_max_videos": 20,
    "daily_sessions": 10,
    "session_gap_minutes": 60,
    "active_hours": ["00:00", "24:00"],
    "peak_avoid": True,
    "peak_windows": ["09:00-12:00", "14:00-18:00"],
    "weekend_all_day": True,
    "browse_material_timeout": 90,
    # 看作品拼图上限由 videovision 内部固定：转述 70 张、看图 50 张（见 videovision.watch）。
    # 下面两项只用于其他投图处截断：
    #   browse_material_max_images      —— adapter.py 收到私信视频后投图前截断张数
    #   browse_material_look_max_images —— main.py QQ 看链接工具返回图、_deliver_material look 模式投图前截断
    "browse_material_max_images": 150,
    "browse_material_look_max_images": 50,
    "vision_prompt": '这是同一条视频里的连续画面（按时间顺序）。\n按时间顺序详细地以讲故事的方式讲清楚这个视频：视频是什么风格，人物为主的视频着重写人物长什么样（相貌，穿搭，身材，风格）、在什么地方、有什么动作，你认为是在干什么，发生了什么；人物不为主（风景/静物/器械等为主）则写景物、物体的动态变化，发生了什么；纯文本类型的视频如聊天记录截图、帖子截图，就表明这是图片中文字，并且文字或对话尽量原样复述，话是谁说的也要说清楚\n标注你认为重要的字幕或文字，没有就不写。\n语气自然，像聊天一样\n字数上限＝图数✖70字，只描述，不脱离画面凭空编故事，不评价内容，禁止总结视频表达、体现、展现了什么',
    "daily_max_shares": 10,
    "share_target_name": "",
    "dm_allow_list": [],
    "dm_reply_enabled": True,
    "like_on_share": True,
    "like_per_day": 0,
    "bridge_url": "http://127.0.0.1:9003",
    "auto_browse_enabled": False,
    "shared_context_enabled": True,
    "shared_qq_umo": "",
    "vision_primary_model": "opencode_go/deepseek-v4.1-flash",
    "vision_fallback_model": "opencode_go/glm-5.3-flash",
    "view_mode": "look",
    "cleanup_enabled": True,
    "cleanup_run_at": "04:30",
    "cleanup_keep_materials": 3,
    "cleanup_summarize": True,
    "cleanup_summary_max_chars": 40,
    "cleanup_summary_keep_hot": 2,
    "cleanup_max_summaries": 15,
    "cleanup_summary_timeout": 30,
    "cleanup_summary_budget": 300,
    "cleanup_dry_run": False,
    "cleanup_skip_minutes": 10,
    "cleanup_retry_after_minutes": 60,
    "cleanup_image_placeholder": "[图片]",
    "comments_fetch_count": 20,
    "comments_hot_count": 5,
    "stt_model": "",
    "bridge_autostart": True,
    "bridge_headless": False,
    "bridge_workdir": "",
    # 本地补丁(bomfix_20261204)：schema 修剪把这项剪掉后，cfg_int 的兜底
    # DEFAULTS[key] 也缺键 → 自主刷一进清理就 KeyError('browse_frames_keep_days')。
    # 值用原面板默认 3（拼图保留天数）。
    "browse_frames_keep_days": 3,
}


# 本地补丁(chatquiet_20261217)：用户最近还在和 bot 说话时，定时自主刷顺延。
# 只拦定时自主刷；手动 /抖音刷一次 和她主动调工具不受影响。
CHAT_QUIET_SECONDS = 180
# 本地补丁(lastminute_20261223)：定时自主刷材料拼好、投给 bot 前，最近这么快内
# 有过真实 QQ 发言就整轮不投（只防几乎同时出现；手动刷不受影响）。
MATERIAL_QUIET_SECONDS = 60
# 本地补丁(a33_20261229)：外部视频 http 下载上限 500MB（分块边下边写），同一口径也用于
# _on_external_video 的大小闸门；仅代码常量，不进面板配置，不动 _conf_schema.json。
EXTERNAL_VIDEO_MAX_BYTES = 500 * 1024 * 1024


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _parse_hhmm(text: str) -> int | None:
    """'09:30' -> 570（分钟）。'24:00' -> 1440。"""
    try:
        h, m = str(text).strip().split(":")
        minutes = int(h) * 60 + int(m)
        return max(0, min(minutes, 24 * 60))
    except Exception:
        return None


@register(PLUGIN_NAME, "local", "抖音自主行为控制：上限、白名单、时段", VERSION, "")
class DouyinControl(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.context = context
        self.config = config if isinstance(config, dict) else {}
        self.data_dir = StarTools.get_data_dir(PLUGIN_NAME)
        os.makedirs(self.data_dir, exist_ok=True)
        self._ledger_path = os.path.join(self.data_dir, "ledger.json")
        self._sched_task = None
        # 本地补丁(chatquiet_20261217)：最近一次真实 QQ 用户发言时间（epoch 秒）。
        self._last_user_chat_ts = 0.0
        self._last_chat_defer_log_ts = 0.0
        # 共享上下文（打标 + QQ/抖音共用对话）子模块实例
        self.shared = _SC_MODULE.SharedContext(self) if _SC_MODULE is not None else None
        # 本地补丁(dycleanup_20261204)：每天清理抖音材料 / 图片路径的子模块
        self._cleanup = _CL_MODULE.DouyinCleanup(self) if _CL_MODULE is not None else None
        logger.info("[douyin] 控制插件已加载，账本：%s", self._ledger_path)

    # ---------------- 后台任务 ----------------

    def _ensure_tasks(self):
        """在主事件循环里确保三个后台任务都活着。"""
        import asyncio

        loop = asyncio.get_running_loop()
        started = False
        # 私信收发已交给平台适配器，这里不再起旧的轮询任务
        if self._sched_task is None or self._sched_task.done():
            self._sched_task = loop.create_task(self._schedule_loop())
            started = True
        if getattr(self, "_super_task", None) is None or self._super_task.done():
            self._super_task = loop.create_task(self._supervise())
            started = True
        if started:
            logger.info("[douyin] 后台任务已在主循环启动")

    @filter.on_plugin_loaded()
    async def _boot_tasks(self, metadata=None, **kwargs):
        try:
            self._ensure_tasks()
        except Exception as e:
            logger.warning("[douyin] 启动后台任务失败：%s", e)
        # 本地补丁(cpretire_20261204)：核心补丁(share430)整体退役——核心已恢复原版
        # （5 处精确反向撤销，detect 复核全 stock），身份统一方案不再需要改核心；
        # 本文件不再引用 core_patch.py（文件已删），插件重载不会自动重打。
        # 共享上下文（本地补丁(b06_20261229)）：旧 boot/apply 空壳已删，加载时不再校准。
        # 本地补丁(dycleanup_20261204)：每天定时清理抖音材料与图片路径
        if self._cleanup is not None:
            try:
                self._cleanup.start()
            except Exception as e:
                logger.warning("[douyin] 历史清理启动失败：%s", e)
        # 平台补建挪到 on_astrbot_loaded：那时 AstrBot 已经把平台加载完，
        # 检查 platform_insts 才准。放在这里会抢跑，导致同一个平台被创建两次。

    async def _ensure_platform(self):
        """平台初始化可能早于插件加载，导致 douyin 实例没被创建；这里补建一次。"""
        pm = getattr(self.context, "platform_manager", None)
        if pm is None:
            return
        for inst in getattr(pm, "platform_insts", []):
            try:
                if inst.meta().name == "douyin":
                    return
            except Exception:
                continue
        cfg_path = os.path.join(
            os.path.dirname(os.path.dirname(self.data_dir)), "cmd_config.json"
        )
        try:
            with open(cfg_path, encoding="utf-8-sig") as f:
                conf = json.load(f)
        except Exception as e:
            logger.warning("[douyin] 读平台配置失败：%s", e)
            return
        entry = None
        for x in conf.get("platform", []):
            if x.get("type") == "douyin":
                entry = x
                break
        if not entry:
            logger.warning("[douyin] 配置里没有 douyin 平台条目")
            return
        await pm.load_platform(entry)
        try:
            for inst in getattr(pm, "platform_insts", []):
                try:
                    if inst.meta().name == "douyin" and not getattr(inst, "_birth", None):
                        inst._birth = "backfill"
                except Exception:
                    continue
        except Exception:
            pass
        logger.info("[douyin] 平台实例已补建（已标记来源=backfill）")

    async def _supervise(self):
        """盯着调度任务，死了就重启（插件加载后任务可能静默退出）。"""
        import asyncio

        while True:
            await asyncio.sleep(60)
            try:
                s = self._sched_task
                if s is None or s.done():
                    logger.warning("[douyin] 调度任务已停止，正在重启")
                    self._sched_task = asyncio.create_task(self._schedule_loop())
            except Exception as e:
                logger.warning("[douyin] 守护任务出错：%s", e)
            # 内置桥守护：/health 不通且过了冷却就拉起 bridgepkg 版。
            # 判据分两档——端口没人(10061 拒绝)是死透，一次就拉；
            # 只有超时(桥单线程，刷视频/抓图文时会卡几秒)才当假警报，
            # 连续两次（间隔≥60 秒）才动手。(fastrefuse_20261205)
            try:
                if (
                    self.cfg_bool("bridge_autostart")
                    and time.time() - getattr(self, "_bridge_spawn_ts", 0) > 120
                ):
                    kind = await self._bridge_fail_kind()
                    if kind != "ok":
                        last_fail = getattr(self, "_bridge_fail_ts", 0)
                        now = time.time()
                        if kind == "refused" or (last_fail and now - last_fail <= 90):
                            self._bridge_fail_ts = 0
                            self._bridge_spawn_ts = now
                            logger.warning(
                                "[douyin] 桥%s，拉起内置桥…",
                                "端口无服务" if kind == "refused" else "连续两次不在线",
                            )
                            await self._spawn_bundled_bridge()
                        else:
                            self._bridge_fail_ts = now
                    else:
                        self._bridge_fail_ts = 0
            except Exception as e:
                logger.warning("[douyin] 桥守护出错：%s", e)

    # ---------------- 配置 ----------------
    def cfg(self, key: str):
        value = self.config.get(key, DEFAULTS.get(key))
        if value is None:
            return DEFAULTS.get(key)
        return value

    def cfg_int(self, key: str) -> int:
        try:
            return int(self.cfg(key))
        except Exception:
            return int(DEFAULTS[key])

    def cfg_bool(self, key: str) -> bool:
        value = self.cfg(key)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on", "开")
        return bool(value)

    def cfg_list(self, key: str) -> list:
        value = self.cfg(key)
        if isinstance(value, list):
            return value
        if isinstance(value, str):
            return [x.strip() for x in value.replace("，", ",").split(",") if x.strip()]
        return list(DEFAULTS.get(key) or [])

    # ---------------- 账本 ----------------

    def _blank_ledger(self) -> dict:
        return {
            "date": _today(),
            "browse": {"videos": 0},
            "share": {"count": 0},
            "like": {"count": 0},
            # 本地补丁(manual_sched_split_20261228)：手动刷/聊天里手动转赞单独记账，不占定时自主刷额度
            "manual": {"videos": 0, "sessions": 0, "shares": 0, "likes": 0},
            "last_session_ts": 0,
            "sessions_today": 0,
            "plan": [],
            "plan_date": "",
        }

    def load_ledger(self) -> dict:
        ledger = self._blank_ledger()
        try:
            if os.path.isfile(self._ledger_path):
                with open(self._ledger_path, encoding="utf-8") as f:
                    saved = json.load(f)
                if saved.get("date") == _today():
                    ledger.update(saved)
                    # 本地补丁(b09_ledger_fields_20261229)：user/dm/shares 已退役、不再记账；
                    # 旧账本里残留的这三个顶层键读入后直接丢弃，下次保存自然清掉，其他旧字段原样保留
                    for _dead in ("user", "dm", "shares"):
                        ledger.pop(_dead, None)
                    # 本地补丁(manual_sched_split_20261228)：旧账本没有 manual、或者只存了半截子字典，
                    # 都按默认 0 补齐，避免缺键
                    manual = self._blank_ledger()["manual"]
                    saved_manual = saved.get("manual")
                    if isinstance(saved_manual, dict):
                        for key in manual:
                            if saved_manual.get(key) is not None:
                                manual[key] = saved_manual[key]
                    ledger["manual"] = manual
                else:
                    # 隔日归零，只保留 last_session_ts 之类无意义，直接重开
                    logger.info("[douyin] 跨天，账本归零")
        except Exception as e:
            logger.warning("[douyin] 读取账本失败：%s", e)
        return ledger

    def save_ledger(self, ledger: dict) -> None:
        try:
            tmp = self._ledger_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(ledger, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self._ledger_path)
        except Exception as e:
            logger.warning("[douyin] 写账本失败：%s", e)

    def record(self, kind: str, amount: int = 1, manual: bool = False) -> dict:
        """记录一次动作。kind: browse（刷视频）/ share（转发）/ like（点赞）。

        本地补丁(manual_sched_split_20261228)：manual=True 记到手动账 ledger["manual"]，
        不占定时自主刷额度；manual=False 才记到定时自主刷的账
        （browse.videos / share.count / like.count；手动轮次在 _browse_session 里记 manual.sessions）。
        browse 两种都照旧更新 last_session_ts，会话间隔行为不变。
        """
        ledger = self.load_ledger()
        if kind == "browse":
            if manual:
                ledger["manual"]["videos"] += amount
            else:
                ledger["browse"]["videos"] += amount
            ledger["last_session_ts"] = int(time.time())
        elif kind == "share":
            if manual:
                ledger["manual"]["shares"] += amount
            else:
                ledger["share"]["count"] += amount
        elif kind == "like":
            if manual:
                ledger["manual"]["likes"] += amount
            else:
                ledger["like"]["count"] += amount
        self.save_ledger(ledger)
        return ledger

    # ---------------- 时段判断 ----------------

    def in_active_hours(self, now: datetime | None = None) -> bool:
        now = now or datetime.now()
        hours = self.cfg_list("active_hours")
        if len(hours) < 2:
            return True
        start = _parse_hhmm(hours[0])
        end = _parse_hhmm(hours[1])
        if start is None or end is None:
            return True
        cur = now.hour * 60 + now.minute
        if start <= end:
            return start <= cur < end
        # 跨零点，例如 22:00 - 06:00
        return cur >= start or cur < end

    def in_peak(self, now: datetime | None = None) -> bool:
        now = now or datetime.now()
        if not self.cfg_bool("peak_avoid"):
            return False
        if now.weekday() >= 5 and self.cfg_bool("weekend_all_day"):
            return False
        cur = now.hour * 60 + now.minute
        for item in self.cfg_list("peak_windows"):
            text = str(item).strip()
            if "-" not in text:
                continue
            left, right = text.split("-", 1)
            start = _parse_hhmm(left)
            end = _parse_hhmm(right)
            if start is None or end is None:
                continue
            if start <= end and start <= cur < end:
                return True
            if start > end and (cur >= start or cur < end):
                return True
        return False

    # ---------------- 闸门 ----------------

    def can_browse(self, now: datetime | None = None, manual: bool = False) -> tuple[bool, str]:
        # 你亲口让她刷：高峰、时段、间隔、条数都不拦，只如实记账
        if manual:
            return True, "ok"

        now = now or datetime.now()
        limit = self.cfg_int("daily_max_videos")
        if limit <= 0:
            return False, "每天最多刷几条=0，自主刷已关闭"

        ledger = self.load_ledger()
        if ledger["browse"]["videos"] >= limit:
            return False, f"今日已刷 {ledger['browse']['videos']}/{limit} 条，达上限"

        if not self.in_active_hours(now):
            return False, "当前不在活动时段"

        if self.in_peak(now):
            return False, "当前是 DeepSeek 高峰时段，避峰中"

        gap = self.cfg_int("session_gap_minutes") * 60
        last = int(ledger.get("last_session_ts") or 0)
        if gap > 0 and last and (time.time() - last) < gap:
            left = int((gap - (time.time() - last)) // 60) + 1
            return False, f"距上次会话不足 {self.cfg_int('session_gap_minutes')} 分钟，还需等约 {left} 分钟"

        return True, "ok"

    def _scheduler_recently_fired(self, window_min: int = 20) -> bool:
        """定时任务（增强计划任务）最近有没有触发过；有就让它在前面。"""
        try:
            base = str(StarTools.get_data_dir("astrbot_plugin_enhanced_scheduler"))
            path = os.path.join(base, "run_logs.json")
            if not os.path.exists(path):
                return False
            data = json.load(open(path, encoding="utf-8"))
            rows = data if isinstance(data, list) else (data.get("logs") or [])
            now = time.time()
            for r in rows[-20:]:
                ts = float((r or {}).get("time") or 0)
                if ts and now - ts < window_min * 60:
                    return True
            return False
        except Exception:
            return False

    def can_share(self, manual: bool = False) -> tuple[bool, str]:
        """额度门卫。本地补丁(sharetgt_20261203)：share_targets 退役，
        名单校验并给 douyin_user_id（面板⑧ 你的抖音号）——填了它就是填了转发给谁。"""
        limit = self.cfg_int("daily_max_shares")
        if limit <= 0 and not manual:
            return False, "每天最多分享几条=0，主动分享已关闭"

        ledger = self.load_ledger()
        if ledger["share"]["count"] >= limit and not manual:
            return False, f"今日已分享 {ledger['share']['count']}/{limit} 条，达上限"

        if not str(self.cfg("douyin_user_id") or "").strip():
            return False, "没有设置你的抖音号（面板⑧ 平台｜你的抖音号）"

        return True, "ok"

    def can_like(self, manual: bool = False) -> tuple[bool, str]:
        # 本地补丁(nosharegate_20261205)：手动点赞不拦
        if manual:
            return True, "ok"
        if not self.cfg_bool("like_on_share"):
            return False, "分享时顺便点赞=关"
        # 本地补丁(likebind_20261203)：点赞与转发绑定——不再单独配条数，
        # 没单独配（=0）就跟随每天分享次数。
        limit = self.cfg_int("like_per_day")
        if limit <= 0:
            limit = self.cfg_int("daily_max_shares")
            if limit <= 0:
                return False, "分享次数为 0，点赞也一起停了"
        ledger = self.load_ledger()
        if ledger["like"]["count"] >= limit:
            return False, f"今日已点赞 {ledger['like']['count']}/{limit} 次，达上限"
        return True, "ok"

    # ---------------- 状态文本 ----------------

    def _share_manual(self) -> bool:
        """本地补丁(nosharegate_20261205)：这一下转发/点赞/转评论算不算「手动」。

        手动来的（你发的命令、聊天里让她转、手动刷那轮里她转）：不拦。
        后台时间表自己跑的那轮（`_material_mode` 且非手动）才守额度。
        """
        if bool(getattr(self, "_round_manual", False)):
            return True
        return not bool(getattr(self, "_material_mode", False))

    # 本地补丁(statuslogin_20261229)：「抖音状态」追加登录结果——
    # 上次扫码记录只读 status.json（历史），当前登录态另向桥 /health 短查（实时）。
    def _last_login_record_text(self) -> str:
        """只读登录工作目录的 status.json，回报上次扫码的历史记录；绝不写文件。"""
        try:
            path = os.path.join(self._bridge_workdir(), "status.json")
            with open(path, encoding="utf-8-sig") as f:
                data = json.load(f)
            mtime = os.path.getmtime(path)
        except FileNotFoundError:
            return "上次扫码记录：没有"
        except Exception:
            return "上次扫码记录：读不到（文件损坏或正在写入）"
        try:
            if not isinstance(data, dict):
                return "上次扫码记录：读不到（文件损坏或正在写入）"
            ok = data.get("ok")
            reason = data.get("reason")
            reason = reason.strip() if isinstance(reason, str) else ""
            if ok is True and reason == "scanned":
                result = "扫码成功（scanned）"
            elif ok is True and reason == "already_logged_in":
                result = "启动时已有登录态（already_logged_in）"
            elif ok is False and reason == "timeout":
                result = "等待扫码超时（timeout）"
            elif reason:
                result = f"其他结果（ok={ok}，reason={reason}）"
            else:
                result = f"结果未知（ok={ok}）"
            started = data.get("time")
            started = str(started).strip() if started not in (None, "") else "未知"
            written = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime))
            cookies = data.get("cookies")
            cookies = "未知" if cookies is None else str(cookies)
        except Exception:
            return "上次扫码记录：读不到（文件损坏或正在写入）"
        return (
            f"上次扫码记录（历史）：{result}；开始于 {started}，"
            f"写入于 {written}，cookies {cookies}；不代表当前登录态"
        )

    async def _current_login_text(self) -> str:
        """向桥 /health 短查一次当前登录态；失败只如实回报，不抛错、不触发任何动作。"""
        try:
            data = await self._bridge_get("/health", timeout=3)
        except Exception:
            return "桥当前登录态：查询失败（桥连不上、忙或异常）"
        if isinstance(data, dict) and data.get("ok") is True:
            if data.get("logged_in") is True:
                return "桥当前登录态：已登录"
            if data.get("logged_in") is False:
                return "桥当前登录态：未登录"
        return "桥当前登录态：查询失败（桥连不上、忙或异常）"

    def status_text(self) -> str:
        ledger = self.load_ledger()
        m = ledger.get("manual") or {}
        lines = [
            "【抖音自主行为 · 今日状态】",
            f"自主刷：{ledger['browse']['videos']}/{self.cfg_int('daily_max_videos')} 条",
            f"分享：{ledger['share']['count']}/{self.cfg_int('daily_max_shares')} 条",
            f"点赞：{ledger['like']['count']}/{self.cfg_int('like_per_day') or self.cfg_int('daily_max_shares')} 次（随转发）",
            f"手动刷：{m.get('videos', 0)} 条 / {m.get('sessions', 0)} 轮，转发 {m.get('shares', 0)} 次，点赞 {m.get('likes', 0)} 次（不占定时额度）",
            f"今日计划还剩：{len(ledger.get('plan') or [])} 次自主刷",
            f"高峰时段：{'是，暂停中' if self.in_peak() else '否'}",
            f"活动时段：{'是' if self.in_active_hours() else '否'}",
        ]
        ok, reason = self.can_browse()
        lines.append(f"现在能不能刷：{'能' if ok else '不能 —— ' + reason}")
        lines.append(self._last_login_record_text())
        return "\n".join(lines)

    # ---------------- 指令 ----------------

    @filter.permission_type(PermissionType.ADMIN)
    @filter.command("抖音查私信")
    async def cmd_dm_check(self, event: AstrMessageEvent):
        """手动查一次私信，用于排查（轮询本身由平台适配器负责）。"""
        name = str(self.cfg("share_target_name") or "").strip()
        lines = [f"目标会话：{name}"]
        try:
            data = await self._bridge_get(f"/dm/latest?name={urllib.parse.quote(name)}")
            latest = str(data.get("text") or "")
            lines.append(f"会话预览：{data.get('preview','')}")
            lines.append(f"最新一条：{latest[:40]}")
        except Exception as e:
            lines.append(f"读取失败：{e}")
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(PermissionType.ADMIN)
    @filter.command("抖音刷一次")
    async def cmd_browse_once(self, event: AstrMessageEvent):
        """手动立刻跑一次自主刷（用于验证）。"""
        # 本地补丁(manual_nogate_20261129)：你亲口说「刷一次」就不拦，
        # 条数、时段、避峰、间隔全部放行，只如实记账（和她自己调的规则一致）。
        ok, reason = self.can_browse(manual=True)
        if not ok:
            yield event.plain_result(f"现在不能刷：{reason}")
            return
        yield event.plain_result("开始刷了，大概需要 1-2 分钟…")
        try:
            done_now = await self._browse_session(manual=True)
        except Exception as e:
            yield event.plain_result(f"刷失败了：{e}")
            return
        ledger = self.load_ledger()
        # 本地补丁(roundreport_20261205)：连轮数一起报——以前只有条数，看不出跑了几轮，
        # 空转那几轮也看不出来（今日累计条数是全天数，不是这一轮的）。
        # 本地补丁(manual_sched_split_20261228)：手动刷的账和定时自主刷的账分开报，手动不占定时额度。
        m = ledger.get("manual") or {}
        yield event.plain_result(
            f"刷完了。本轮 {int(done_now or 0)} 条；"
            f"手动刷账：今日 {m.get('videos', 0)} 条 / {int(m.get('sessions', 0) or 0)} 轮，"
            f"转发 {m.get('shares', 0)} 次，点赞 {m.get('likes', 0)} 次（不占定时额度）；"
            f"定时自主刷账：今日 {ledger['browse']['videos']} 条 / {int(ledger.get('sessions_today', 0) or 0)} 轮，"
            f"转发 {ledger['share']['count']} 次，点赞 {ledger['like']['count']} 次"
        )

    @filter.permission_type(PermissionType.ADMIN)
    @filter.command("抖音状态")
    async def cmd_status(self, event: AstrMessageEvent):
        # 本地补丁(statuslogin_20261229)：原有状态（末尾已带上次扫码历史）+ 桥当前登录态（实时）。
        text = self.status_text()
        login_line = await self._current_login_text()
        yield event.plain_result(text + "\n" + login_line)

    # ---------------- 标题 → modal_id ----------------

    def _feed_cache_file(self):
        from pathlib import Path

        return Path(self.data_dir) / "feed_cache.json"

    def _load_feed_cache(self) -> list:
        try:
            data = json.loads(self._feed_cache_file().read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _cache_feed(self, items) -> None:
        if not items:
            return
        try:
            old = self._load_feed_cache()
            seen = {self._norm_title(x.get("title")) for x in old}
            fresh = [
                x
                for x in items
                if x.get("modal_id") and self._norm_title(x.get("title")) not in seen
            ]
            merged = (fresh + old)[:200]
            self._feed_cache_file().write_text(
                json.dumps(merged, ensure_ascii=False), encoding="utf-8"
            )
        except Exception as e:
            logger.info("[douyin] 写推荐流缓存失败：%s", e)

    @staticmethod
    def _norm_title(s) -> str:
        return "".join(str(s or "").split())

    def _match_modal_id(self, items, title) -> str:
        target = self._norm_title(title)
        if not target:
            return ""
        items = items or []
        for it in items:
            if self._norm_title(it.get("title")) == target:
                return str(it.get("modal_id") or "")
        for it in items:
            t = self._norm_title(it.get("title"))
            if not t:
                continue
            # 本地补丁(share_contain_20261210)：包含就算命中。
            # 原来还有一道「短句至少占长句 45%」的长度闸，但两边根本不是同类文本
            # （她传正文，缓存是整块卡片），同一条也会被拒（2026-12-10 12:07 第17集）。
            if target in t or t in target:
                return str(it.get("modal_id") or "")
        return ""

    async def _modal_id_for_title(self, title: str, scan: int = 10) -> str:
        """按标题找 modal_id：本地缓存 → 桥的 /video_id。查不到就返回空，不再刷推荐流。"""
        mid = self._match_modal_id(self._load_feed_cache(), title)
        if mid:
            return mid
        try:
            data = await self._bridge_get(
                f"/video_id?title={urllib.parse.quote(str(title or ''))}"
            )
            mid = str(data.get("modal_id") or "")
            if mid:
                return mid
        except Exception as e:
            logger.info("[douyin] /video_id 不可用（%s）", e)
        # 以前这里会兜底刷一次推荐流（/feed）。但 feed() 一旦发现页面停在
        # 视频浮层上就会整页回首页，等于把正在看的东西炸掉。
        # 缓存和桥上的 /video_id 都没命中，就当作找不到，交给调用方提示。
        logger.info("[douyin] 按标题没找到 modal_id：%s", str(title or "")[:40])
        return ""

    # ---------------- 抖音桥工具 ----------------

    def _bridge_url(self) -> str:
        return str(self.cfg("bridge_url") or "http://127.0.0.1:9003").rstrip("/")

    # ---------------- 内置桥（bridgepkg 收编版） ----------------

    def _bridge_port(self) -> int:
        from urllib.parse import urlparse

        u = urlparse(self._bridge_url())
        return u.port or 9003

    def _bridge_workdir(self) -> str:
        """优先级：面板配置（兼容老用户）→ 状态文件（bridge_workdir.txt）→ 默认。

        本地补丁(panelslim_20261203)：面板不再显示该项，但工作目录是登录态的命根子，
        迁到插件自己的状态文件里，不随 AstrBot 的 schema 修剪丢失。
        """
        v = str(self.cfg("bridge_workdir") or "").strip()
        if v:
            return v
        try:
            with open(
                os.path.join(self.data_dir, "bridge_workdir.txt"), encoding="utf-8-sig"
            ) as f:
                v = f.read().strip()
            if v:
                return v
        except Exception:
            pass
        return os.path.join(self.data_dir, "bridge")

    def _bridge_env(self) -> dict:
        env = dict(os.environ)
        env["BRIDGE_PORT"] = str(self._bridge_port())
        env["BRIDGE_WORKDIR"] = self._bridge_workdir()
        env["BRIDGE_PEER"] = str(self.cfg("share_target_name") or "")
        env["BRIDGE_HEADLESS"] = "1" if self.cfg_bool("bridge_headless") else ""
        env["PYTHONIOENCODING"] = "utf-8"
        # 本地补丁(envfix_20261203)：pythonw 起桥用的是裸 python（无窗口版），
        # playwright/Pillow 装在实例 venv 的 site-packages 里；核心进程能 import
        # 是因为启动器注入了进程级 PYTHONPATH——换环境继承不到，显式补上。
        try:
            instance = os.path.dirname(
                os.path.dirname(os.path.dirname(os.path.dirname(self.data_dir)))
            )
            venv_sp = os.path.join(instance, "venv", "Lib", "site-packages")
            if os.path.isdir(venv_sp):
                old = env.get("PYTHONPATH") or ""
                if venv_sp not in old:
                    env["PYTHONPATH"] = venv_sp + (os.pathsep + old if old else "")
        except Exception:
            pass
        return env

    async def _bridge_fail_kind(self) -> str:
        """探测桥：ok / refused(端口没人=10061，死透) / down(超时等，可能假死)。"""
        import anyio
        import urllib.error
        import urllib.request

        def call():
            with urllib.request.urlopen(self._bridge_url() + "/health", timeout=3) as r:
                return "ok"

        try:
            return await anyio.to_thread.run_sync(call)
        except urllib.error.URLError as e:
            reason = getattr(e, "reason", None)
            if isinstance(reason, ConnectionRefusedError) or "10061" in str(reason):
                return "refused"
            return "down"
        except Exception:
            return "down"

    async def _spawn_bundled_bridge(self) -> None:
        """拉起收编版桥（bridgepkg/service.py）：独立进程，与 AstrBot 解耦。

        本地补丁(bridgebundle_20261203)：桥不在线时由守护循环调用；
        外部桥活着时永远走不到这里。首次部署会先补装 playwright 的 Chromium。
        """
        import asyncio
        import anyio
        import subprocess

        pkg = os.path.join(_HERE, "bridgepkg")
        base = self._bridge_workdir()
        os.makedirs(os.path.join(base, "logs"), exist_ok=True)
        marker = os.path.join(base, ".pw_ok")
        if not os.path.exists(marker):
            # 本地补丁(chromium_install_20261229)：安装改为后台任务，不阻塞守护循环；
            # 本轮不拉桥，等装好写好 .pw_ok 后由下一轮守护再拉起。
            task = getattr(self, "_pw_install_task", None)
            if task is not None and not task.done():
                logger.info("[douyin] Chromium 仍在后台安装，等装好再拉起桥")
                return
            logger.info("[douyin] 首次拉起内置桥：后台安装 playwright Chromium（可能要几分钟，不阻塞守护）")
            self._pw_install_task = asyncio.create_task(self._install_chromium(marker))
            return
        logf = open(os.path.join(base, "logs", "spawn.log"), "ab")

        def _spawn():
            flags = 0
            if sys.platform == "win32":
                # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP：AstrBot 退出桥不陪葬
                flags = 0x00000008 | 0x00000200
            # 本地补丁(taskbarhide_20261203)：用无窗口的 pythonw 起桥——
            # python.exe 的控制台窗口偶尔会在任务栏留一坨
            py = sys.executable
            pyw = os.path.join(os.path.dirname(py), "pythonw.exe")
            if os.path.isfile(pyw):
                py = pyw
            subprocess.Popen(
                [py, os.path.join(pkg, "service.py")],
                cwd=pkg,
                env=self._bridge_env(),
                stdout=logf,
                stderr=logf,
                creationflags=flags,
                close_fds=True,
            )

        await anyio.to_thread.run_sync(_spawn)
        logger.info(
            "[douyin] 内置桥已拉起：端口 %s，工作目录 %s（浏览器起来约需十几秒）",
            self._bridge_port(),
            base,
        )

    async def _install_chromium(self, marker: str) -> bool:
        """本地补丁(chromium_install_20261229)：后台安装 playwright Chromium。

        仅当安装命令返回码为 0 时才写 .pw_ok；非零、超时或异常都只记 warning，
        不写标记，由下一轮守护重新起任务重试。
        """
        import anyio
        import subprocess

        label = "[douyin] playwright Chromium 安装"

        def _tail(raw) -> str:
            if raw is None:
                return ""
            if isinstance(raw, (bytes, bytearray)):
                text = bytes(raw).decode("utf-8", errors="replace")
            else:
                text = str(raw)
            return text[-500:]

        def _install():
            return subprocess.run(
                [sys.executable, "-m", "playwright", "install", "chromium"],
                timeout=3600,
                capture_output=True,
            )

        try:
            res = await anyio.to_thread.run_sync(_install)
        except subprocess.TimeoutExpired as e:
            logger.warning(
                "%s超时（timeout=%s 秒），stderr 尾部：%s",
                label,
                getattr(e, "timeout", None),
                _tail(getattr(e, "stderr", None)),
            )
            return False
        except Exception as e:
            logger.warning("%s异常：%r", label, e)
            return False

        rc = getattr(res, "returncode", None)
        if rc != 0:
            logger.warning(
                "%s失败：退出码 %s，stderr 尾部：%s",
                label,
                rc,
                _tail(getattr(res, "stderr", None)),
            )
            return False

        try:
            with open(marker, "w", encoding="utf-8") as f:
                f.write("ok\n")
        except Exception as e:
            logger.warning("%s成功但写标记失败（%s）：%r", label, marker, e)
            return False
        logger.info("%s成功：退出码 0，已写标记 %s", label, marker)
        return True

    async def _bridge_get(self, path: str, timeout: int = 180) -> dict:
        import anyio
        import urllib.request

        def call():
            req = urllib.request.Request(
                self._bridge_url() + path,
                headers={"X-Client": "astrbot-main"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))

        return await anyio.to_thread.run_sync(call)

    async def _bridge_post(self, path: str, payload: dict, timeout: int = 180) -> dict:
        import anyio
        import urllib.request

        def call():
            req = urllib.request.Request(
                self._bridge_url() + path,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Client": "astrbot-main"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                try:
                    detail = json.loads(e.read().decode("utf-8")).get("error", "")
                except Exception:
                    detail = ""
                raise RuntimeError(detail or f"HTTP {e.code}")

        return await anyio.to_thread.run_sync(call)

    # 本地补丁(browse_now_20261129)：让她自己能主动触发一轮完整的自主刷。
    @filter.llm_tool(name="douyin_browse_now")
    async def tool_browse_now(self, event: AstrMessageEvent):
        """立刻让「自主刷」跑一轮：看几条视频、自己决定转不转，1-2 分钟完成。

        后台跑，材料会投到抖音会话里（她在那儿看、在那儿回）。不用等结果。
        """
        ok, reason = self.can_browse(manual=True)
        if not ok:
            return f"现在不能刷：{reason}"
        task = getattr(self, "_manual_browse_task", None)
        if task is not None and not task.done():
            return "已经有一轮在刷了，等它跑完再说。"

        import asyncio as _aio

        async def _run():
            try:
                await self._browse_session(manual=True)
                logger.info("[douyin] 她触发的自主刷跑完了")
            except Exception as e:
                logger.warning("[douyin] 她触发的自主刷失败：%s", e)

        self._manual_browse_task = _aio.create_task(_run())
        # 本地补丁(browse_now_quiet_20261129)：插件不往对话里塞通知，只说给模型听
        return "已经在后台开刷了，大概 1-2 分钟；材料会投到抖音会话里。"

    @filter.llm_tool(name="douyin_dm_read")
    async def tool_dm_read(self, event: AstrMessageEvent, name: str = "", limit: int = 10):
        """读取抖音私信：不填会话名则列会话，填了就返回该会话最近的消息。

        Args:
            name(string): 会话名，例如联系人昵称；留空表示只列会话
            limit(number): 最多返回多少条消息，默认 10
        """
        try:
            if not name:
                data = await self._bridge_get("/dm/list")
                items = data.get("items") or []
                if not items:
                    return "私信列表是空的，或者面板没打开。"
                return "会话列表：\n" + "\n".join(
                    f"- {x.get('name','')}：{x.get('preview','')}" for x in items
                )
            data = await self._bridge_get(
                f"/dm/read?name={urllib.parse.quote(name)}&limit={max(1, min(int(limit or 10), 30))}"
            )
        except Exception as e:
            return f"读私信失败：{e}"

        items = data.get("items") or []
        if not items:
            return f"「{name}」这个会话没有读到消息。"
        lines = [f"「{name}」最近的消息（按时间顺序）："]
        for m in items:
            who = "我" if m.get("isMine") else "对方"
            lines.append(f"{who}：{m.get('text','')}")
        return "\n".join(lines)

    @filter.llm_tool(name="douyin_dm_send")
    async def tool_dm_send(self, event: AstrMessageEvent, name: str, text: str):
        """给抖音某个会话发一条私信。

        Args:
            name(string): 会话名，例如联系人昵称
            text(string): 要发送的内容
        """
        if not self.cfg_bool("dm_reply_enabled"):
            return "私信自动回复已关闭，没发。"
        allow = [str(x) for x in self.cfg_list("dm_allow_list")]
        if allow and not any(a in name for a in allow):
            return f"「{name}」不在允许回复的名单里，没发。"
        try:
            data = await self._bridge_post("/dm/send", {"name": name, "text": text})
        except Exception as e:
            return f"发送失败：{e}"
        return "发出去了。" if data.get("ok") else "发送没成功，检查一下会话名或登录态。"

    @filter.llm_tool(name="douyin_like")
    async def tool_like(self, event: AstrMessageEvent, title: str):
        """给刚才刷到的某条视频点赞（标题用最近一轮自主刷材料里的那个）。

        Args:
            title(string): 视频标题，用最近一轮自主刷材料里的那个标题
        """
        ok, reason = self.can_like(manual=self._share_manual())
        if not ok:
            return f"不能点赞：{reason}"
        try:
            data = await self._bridge_post("/like", {"title": title})
        except Exception as e:
            return f"点赞失败：{e}"
        if data.get("liked"):
            self.record("like", 1, manual=self._share_manual())
            return f"赞了：{data.get('title','')[:40]}（{data.get('before')} → {data.get('after')}）"
        return f"点了，但数字没变（可能是万级显示看不出）：{data.get('title','')[:40]}"

    @filter.llm_tool(name="douyin_comments")
    async def tool_comments(self, event: AstrMessageEvent, title: str, count: int = 8):
        """看某条视频的热门评论，判断它到底好不好笑、有没有信息量。

        Args:
            title(string): 视频标题，用最近一轮自主刷材料里的那个标题
            count(number): 看几条，默认 8
        """
        try:
            data = await self._bridge_post(
                "/comments", {"title": title, "n": max(1, min(int(count or 8), 50))}
            )
        except Exception as e:
            return f"看评论失败：{e}"
        items = data.get("items") or []
        if not items:
            return "没抓到评论（可能是新视频还没人评论）。"
        lines = [f"「{title[:30]}」的热评："]
        for i, c in enumerate(items, 1):
            lines.append(
                f"{i}. {c.get('author','')}（{c.get('likes','')} 赞）：{c.get('text','')}"
            )
        return "\n".join(lines)

    @filter.llm_tool(name="douyin_watch")
    async def tool_watch(self, event: AstrMessageEvent, title: str = "", mode: str = "full"):
        """真正打开某个视频看画面和字幕，得到画面描述和音轨转写（耗时约 30-90 秒）。

        Args:
            title(string): 视频标题，用最近一轮自主刷材料里的那个标题
            mode(string): full（画面+转写）或 light（只看画面，快）
        """
        mid = await self._modal_id_for_title(title)
        if not mid:
            return "推荐流里已经没有这条了，先重新刷一次。"

        url = f"https://www.douyin.com/video/{mid}"
        try:
            info = await self._watch_url(url)
        except Exception as e:
            return f"看视频失败：{e}"
        return str(info.get("text", ""))[:1500]

    # ---------------- 本地补丁(sharelilnk_20261128) ----------------
    # QQ 里发来的抖音链接：跟着 view_mode 走。
    # look/both 时把抽帧拼图压小后作为工具结果的图片返回，core 会缓存并在同一轮塞进
    # 上下文，模型当轮就能看见，不必等到下一轮。
    @staticmethod
    def _tool_result_with_images(text: str, images: list[str]):
        """把文字 + 图片打成 MCP 工具结果；任何一步失败都退回纯文字。"""
        try:
            import base64

            from mcp import types as _mcp_types
        except Exception as e:  # noqa: BLE001
            logger.warning("[douyin] 打包图片工具结果失败，退回纯文字：%s", e)
            return text
        content = [_mcp_types.TextContent(type="text", text=text)]
        for path in images:
            try:
                with open(path, "rb") as fh:
                    data = base64.b64encode(fh.read()).decode("ascii")
            except Exception as e:  # noqa: BLE001
                logger.warning("[douyin] 读拼图失败，跳过：%s（%s）", path, e)
                continue
            content.append(
                _mcp_types.ImageContent(type="image", data=data, mimeType="image/jpeg")
            )
        if len(content) == 1:
            return text
        return _mcp_types.CallToolResult(content=content)

    def _shrink_sheets(self, paths: list[str]) -> list[str]:
        """把拼图压到长边 1280 / JPEG q82，落到 data_dir\\tool_sheets\\<日期>\\。

        拼图原图是 1920×1080 的 JPEG（每张 200–400 KB），11 张直接 base64 会到 4 MB+；
        压小之后每张约 120–180 KB，请求体和 token 都更可控。
        """
        if not paths:
            return []
        out_dir = os.path.join(self.data_dir, "tool_sheets", time.strftime("%Y%m%d"))
        try:
            os.makedirs(out_dir, exist_ok=True)
        except Exception as e:  # noqa: BLE001
            logger.warning("[douyin] 建拼图缓存目录失败：%s", e)
            return []
        shrunk: list[str] = []
        try:
            from PIL import Image as _PILImage
        except Exception:  # noqa: BLE001
            _PILImage = None
        for idx, src in enumerate(paths):
            if not os.path.isfile(src):
                continue
            dst = os.path.join(out_dir, "s%02d_%s.jpg" % (idx, time.strftime("%H%M%S")))
            try:
                if _PILImage is not None:
                    with _PILImage.open(src) as im:
                        im = im.convert("RGB")
                        im.thumbnail((1280, 1280))
                        im.save(dst, "JPEG", quality=82, optimize=True)
                else:
                    shutil.copy2(src, dst)
                shrunk.append(dst)
            except Exception as e:  # noqa: BLE001
                logger.warning("[douyin] 压缩拼图失败，跳过：%s（%s）", src, e)
        return shrunk

    @filter.llm_tool(name="douyin_see_link")
    async def tool_see_link(self, event: AstrMessageEvent, url: str):
        """看用户发来的抖音链接：下载视频、抽帧读画面、转写台词（约 30-90 秒）。

        Args:
            url(string): 抖音分享链接，例如 https://v.douyin.com/xxxx/
        """
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if "GroupMessage" in umo:
            return "群里不看了，抖音链接只在私聊里处理。"
        url = (url or "").strip()
        if "douyin.com" not in url:
            return "这不是抖音链接。"
        view = _norm_view(self.cfg("view_mode"))
        want_sheets = view == "look"
        try:
            res = await self._watch_url(url, view=view)
        except Exception as e:
            return f"看链接失败：{type(e).__name__}: {e}"
        # 本地补丁(toolcard_20261207)：工具返回值也统一成【发来…】卡片
        head = self._card_text(res, view, "【发来抖音视频】")
        if not want_sheets:
            return head[:1500]
        sheets = [str(p) for p in (res.get("sheets") or []) if os.path.isfile(str(p))]
        cap = self.cfg_int("browse_material_look_max_images")
        if cap and cap > 0:
            sheets = sheets[:cap]
        small = self._shrink_sheets(sheets)
        if not small:
            return head + "\n（没有抽到能看的画面）"
        return self._tool_result_with_images(head, small)

    @filter.llm_tool(name="douyin_share_comment")
    async def tool_share_comment(self, event: AstrMessageEvent, title: str, author: str = "", text: str = ""):
        """把某条视频下的一条评论用抖音原生转发功能分享出去（视频 + 评论卡片）。

        Args:
            title(string): 视频标题，用最近一轮自主刷材料里的那个标题
            author(string): 评论作者名，留空则用热评第一条
            text(string): 评论内容前几个字，用于定位，可留空
        """
        if not str(self.cfg("douyin_user_id") or "").strip():
            return "没有设置你的抖音号（面板⑧ 平台｜你的抖音号）。"
        if not self.cfg_bool("comment_share_enabled"):
            return "评论转发已在设置里关掉了，只转视频本体就行。"
        _ok, _why = self.can_share(manual=self._share_manual())
        if not _ok:
            return f"不能分享：{_why}"
        target_name = str(self.cfg("share_target_name") or "").strip() or str(
            self.cfg("douyin_user_id") or ""
        ).strip()
        payload = {
            "title": title, "target": target_name, "author": author, "text": text,
        }
        mid = self._material_mid_for(title)
        if mid:
            payload["modal_id"] = mid
        try:
            data = await self._bridge_post("/share_comment", payload)
        except Exception as e:
            return f"评论转发失败：{e}"
        if not data.get("ok"):
            return f"评论转发没成功：{data.get('error') or data}"
        self.record("share", 1, manual=self._share_manual())
        self._notify_decision(("comment", title))
        return f"把 {data.get('author','')} 的评论「{data.get('text','')}」转发给 {target_name} 了。"

    @filter.llm_tool(name="douyin_comment")
    async def tool_comment(self, event: AstrMessageEvent, title: str, text: str):
        """在刚刷到的这条视频的作品评论区发一条普通评论，不 @ 人。

        Args:
            title(string): 用最近一轮自主刷材料里的视频标题
            text(string): 要发的评论
        """
        if not getattr(self, "_material_mode", False) or not text.strip():
            return "没发评论：只能在当前自主刷材料轮使用，评论不能为空。"
        mid = self._material_mid_for(title)
        if not mid:
            return "没发评论：标题不是当前自主刷材料里的视频。"
        try:
            data = await self._bridge_post(
                "/comment_video", {"modal_id": mid, "text": text.strip()}, timeout=150
            )
        except Exception as e:
            return f"发评论失败：{e}"
        return f"已评论：「{text.strip()[:80]}」" if data.get("ok") else f"发评论失败：{data.get('error')}"

    @filter.llm_tool(name="douyin_share")
    async def tool_share(self, event: AstrMessageEvent, title: str):
        """把刷到的视频用抖音原生转发功能分享给别人（默认转发名单里的第一个）。

        Args:
            title(string): 视频标题，用最近一轮自主刷材料里的那个标题
        """
        if not str(self.cfg("douyin_user_id") or "").strip():
            return "没有设置你的抖音号（面板⑧ 平台｜你的抖音号）。"
        target_name = str(self.cfg("share_target_name") or "").strip() or str(
            self.cfg("douyin_user_id") or ""
        ).strip()
        material_mode = bool(getattr(self, "_material_mode", False))
        ok, reason_txt = self.can_share(manual=self._share_manual())
        if not ok:
            return f"不能分享：{reason_txt}"
        mid = self._material_mid_for(title) if material_mode else ""
        if not mid:
            # 本地补丁(share_fuzzy_20261129)
            # feed_cache 里的 title 是整块卡片文本（@作者 / ·x天前 / 正文 / #话题），
            # 她传进来的是剥干净的一句，精确比对必然不相等 —— 于是 modal_id 为空，
            # 桥收到空 id 直接抛 RuntimeError（2026-11-29 12:29:58 那次）。
            # 改用 _match_modal_id：先精确、再双向包含。
            try:
                mid = self._match_modal_id(self._load_feed_cache(), title)
            except Exception:
                mid = ""
        if not mid:
            return (
                "没找到这条的作品 id，先不分享了（缓存和桥上都对不上这个标题）。"
                "如果这条刚刷到，直接说「分享当前这条」更稳。"
            )

        try:
            _like_ok, _ = self.can_like(manual=self._share_manual())
            data = await self._bridge_post(
                "/share",
                {
                    "target": target_name,
                    "title": title,
                    "modal_id": mid,
                    "like": _like_ok,
                },
            )
        except Exception as e:
            return f"分享失败：{e}"

        if not data.get("ok"):
            return f"分享没成功（目标：{target_name}），可能是分享面板里找不到这个人。"

        # 点赞已经在桥里、在同一个弹窗内完成，这里只记账
        liked = ""
        if data.get("liked"):
            self.record("like", 1, manual=self._share_manual())
            liked = "，顺手点了赞"

        self.record("share", 1, manual=self._share_manual())
        # 报「实际转出去的是什么」时以我们请求的那条为准：
        # 按 modal_id 直开的情况下，页面里抓来的 desc 常常是上一屏留下的旧内容。
        actual = str(data.get("wanted") or title or data.get("shared_desc") or "")[:60]
        self._notify_decision(("video", title))
        return (
            f"分享给 {target_name} 了{liked}。"
            f"实际转出去的是：{actual}"
        )

    # ---------------- 自主开口 ----------------

    async def speak(self, prompt: str) -> str:
        """让她直接说一句（独立调用，不带聊天历史；人设由会话那边管，这里不注入）。

        本地补丁(nopersona_20261203)：人设面板项、_persona_prompt 和 system_prompt
        注入都删了——从没有独立人设，读到的永远是空，纯死代码。
        """
        provider = self.context.get_using_provider()
        if not provider:
            raise RuntimeError("没有可用的对话模型")
        resp = await provider.text_chat(prompt=prompt)
        return (getattr(resp, "completion_text", "") or "").strip()

    @filter.permission_type(PermissionType.ADMIN)
    @filter.command("抖音说一句")
    async def cmd_say(self, event: AstrMessageEvent):
        try:
            text = await self.speak("用你的语气，随口说一句今天的状态，不超过 30 字。不要解释。")
        except Exception as e:
            yield event.plain_result(f"开口失败：{type(e).__name__} {e}")
            return
        yield event.plain_result(text or "（没说出话）")

    @filter.permission_type(PermissionType.ADMIN)
    @filter.command("抖音扫码登录")
    async def cmd_bridge_login(self, event: AstrMessageEvent):
        """桥没有登录态时，让后台桥自己的窗口显示抖音登录页（10 分钟内有效）。"""
        # 本地补丁(login_own_window_20261229)：不再 spawn login.py。以前另开
        # Chromium 会和后台桥抢同一份 profile 的锁；现在只让桥在自己的窗口里
        # 打开登录页，cookie 由桥自己实时读取，/health 顺带写 status.json。
        try:
            h = await self._bridge_get("/health", timeout=5)
        except Exception:
            h = None
            yield event.plain_result(
                "桥还没起来（可能还在首次下载浏览器），等一会儿再发「抖音扫码登录」。"
            )
            return
        if not isinstance(h, dict):
            h = {}
        if h.get("logged_in"):
            yield event.plain_result("桥已有登录态，不用重新扫码。")
            return
        if not h.get("ok"):
            yield event.plain_result("桥还没准备好，等一会儿再发「抖音扫码登录」。")
            return
        try:
            res = await self._bridge_post("/login/start", {"wait": 600}, timeout=90)
        except Exception as e:
            yield event.plain_result(f"拉起扫码窗口失败：{e}")
            return
        if not isinstance(res, dict):
            res = {}
        if res.get("already"):
            yield event.plain_result("桥已有登录态，不用重新扫码。")
            return
        if not res.get("ok"):
            reason = res.get("reason") or ""
            if reason == "headless":
                yield event.plain_result(
                    "当前桥设置成不显示窗口，扫码窗口打不开；请先关掉无窗口模式并重启后再试。"
                )
            elif reason == "busy":
                yield event.plain_result("桥正忙，等几秒再发「抖音扫码登录」。")
            elif reason in ("bridge_not_ready", "browser_dead"):
                yield event.plain_result("桥还没准备好，等一会儿再发「抖音扫码登录」。")
            else:
                yield event.plain_result(
                    f"扫码窗口没打开：{res.get('error') or res.get('reason') or '未知原因'}"
                )
            return
        base = self._bridge_workdir()
        msg = (
            "登录窗口已打开（用的是后台桥自己的窗口，不会再另开一个浏览器）。\n"
            "请在 10 分钟内用手机抖音扫码确认；完成后发「抖音状态」看登录结果。\n"
            f"登录态目录：{base}{os.sep}profile"
        )
        if res.get("warning"):
            msg += "\n页面打开有点慢；如果窗口里没看到二维码，在窗口里点一下登录或刷新。"
        yield event.plain_result(msg)

    # ---------------- 共享上下文（QQ 打标 + 合并对话） ----------------

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def _shared_tag(self, event: AstrMessageEvent):
        """给 QQ 侧消息加【QQ】前缀；其它平台原样放行。"""
        self._note_user_chat(event)
        if self.shared is not None:
            self.shared.tag(event)

    def _note_user_chat(self, event: AstrMessageEvent) -> None:
        """本地补丁(chatquiet_20261217)：记下真实 QQ 用户发言时间。

        只认 aiocqhttp 平台的入站消息；增强计划任务伪造的 <scheduled_task>
        不算“用户在说话”，抖音事件也不算。写失败一律忽略，不影响消息处理。
        """
        try:
            # 本地补丁(a29_20261229)：平台名统一取 douyin_control_shared.QQ_PLATFORM。
            if str(event.get_platform_name() or "") != _mod_s.QQ_PLATFORM:
                return
            text = str(getattr(event, "message_str", "") or "").lstrip()
            if text.startswith("<scheduled_task>"):
                return
            self._last_user_chat_ts = time.time()
        except Exception:
            pass

    # ---------------- 外部平台直接发来的视频文件 ----------------

    _VIDEO_EXTS = (".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".flv", ".wmv")

    @staticmethod
    def _uri_to_path(raw: str) -> str:
        """file:// 转本地路径；其它原样返回。"""
        if not raw:
            return ""
        if not raw.lower().startswith("file://"):
            return raw
        try:
            from urllib.parse import unquote, urlparse
            from urllib.request import url2pathname

            return url2pathname(unquote(urlparse(raw).path))
        except Exception:
            return ""

    def _materialize_video(self, raw: str) -> str:
        """把组件里的 file/url 变成可读的本地路径：file:// 转路径、http 下载、base64 落盘。"""
        raw = str(raw or "").strip()
        if not raw:
            return ""
        if raw.lower().startswith("base64://"):
            try:
                import base64 as _b64
                import tempfile as _tf

                data = _b64.b64decode(raw[len("base64://"):], validate=False)
                fd, p = _tf.mkstemp(prefix="extvideo_", suffix=".mp4")
                os.close(fd)
                with open(p, "wb") as f:
                    f.write(data)
                return p
            except Exception as e:
                logger.warning("[douyin] 外部视频 base64 落盘失败：%s", e)
                return ""
        p = self._uri_to_path(raw)
        if p and os.path.isfile(p):
            return p
        if raw.lower().startswith(("http://", "https://")):
            p = ""
            try:
                import tempfile as _tf
                import urllib.request as _ur

                req = _ur.Request(raw, headers={"User-Agent": "Mozilla/5.0"})
                fd, p = _tf.mkstemp(prefix="extvideo_", suffix=".mp4")
                os.close(fd)
                with _ur.urlopen(req, timeout=120) as r, open(p, "wb") as f:
                    left = EXTERNAL_VIDEO_MAX_BYTES
                    while True:
                        chunk = r.read(1024 * 1024)
                        if not chunk:
                            break
                        left -= len(chunk)
                        if left < 0:
                            raise ValueError(
                                "视频超过 %dMB" % (EXTERNAL_VIDEO_MAX_BYTES // (1024 * 1024))
                            )
                        f.write(chunk)
                return p
            except Exception as e:
                # 本地补丁(a33_20261229)：只清理本次 mkstemp 的半截文件，避免失败留下 extvideo_*.mp4。
                # （base64 分支与其他临时文件清理不在本次范围，未改。）
                if p:
                    try:
                        os.remove(p)
                    except OSError:
                        pass
                logger.warning("[douyin] 外部视频下载失败：%s", e)
                return ""
        return ""

    def _incoming_video_path(self, event: AstrMessageEvent) -> str:
        """从消息链里找出视频文件并落到本地路径（QQ 等平台直接发来的文件/视频）。"""
        try:
            from astrbot.api.message_components import File as _File
            from astrbot.api.message_components import Video as _Video
        except Exception:
            return ""
        seen = []
        for comp in event.get_messages() or []:
            try:
                if isinstance(comp, _Video):
                    cand = [
                        str(getattr(comp, "path", "") or ""),
                        str(getattr(comp, "file", "") or ""),
                        str(getattr(comp, "url", "") or ""),
                    ]
                elif isinstance(comp, _File):
                    cand = []
                    try:
                        cand.append(str(comp.file or ""))
                    except Exception:
                        pass
                    cand.append(str(getattr(comp, "file_", "") or ""))
                    cand.append(str(getattr(comp, "url", "") or ""))
                else:
                    continue
            except Exception:
                continue
            seen.append((type(comp).__name__, [c[:120] for c in cand if c]))
            for raw in cand:
                p = self._materialize_video(raw)
                if p and os.path.isfile(p):
                    if os.path.splitext(p)[1].lower() in self._VIDEO_EXTS:
                        return p
        if seen:
            logger.info("[douyin] 消息里有文件但没解析出视频：%s", seen)
        return ""

    def _card_text(
        self,
        res: dict,
        view: str,
        head: str = "【发来视频】",
        prefix: str = "",
    ) -> str:
        """拼【发来…】卡片正文：标题 / 视频或图文 / 音频。工具与消息钩子共用。"""
        raw = res.get("raw") or {}
        desc = " ".join(
            str(d).strip() for d in (raw.get("descriptions") or []) if str(d).strip()
        )
        asr = str(raw.get("transcript") or "").strip()
        if view == "look":
            desc = ""
        is_post = bool(raw.get("is_post"))
        if is_post and head.endswith("视频】"):
            head = head[: -len("视频】")] + "图文】"
        label = "图文：" if is_post else "视频："
        lines = [head]
        # 标题：QQ 直传文件的标题是 fileseg_/media_video_ 这类临时名，不当标题
        _title = str(raw.get("title") or "").strip()
        if _title and not _title.startswith(
            ("fileseg_", "media_video_", "extvideo_", "qqvideo_")
        ):
            lines.append("标题：" + _title)
        lines.append((label + desc) if desc else label)
        if asr:
            lines.append("音频的文字：" + asr)
        card = "\n".join(lines)
        if prefix:
            card = prefix.strip() + "\n" + card
        return card

    def _emit_video_card(
        self,
        event: AstrMessageEvent,
        res: dict,
        view: str,
        head: str = "【发来视频】",
        shrink: bool = False,
        prefix: str = "",
    ) -> bool:
        """把看完的结果写成【发来视频】卡片，替换掉这条消息。"""
        card = self._card_text(res, view, head, prefix)
        sheets = [p for p in (res.get("sheets") or []) if os.path.isfile(str(p))]
        if shrink and sheets:
            try:
                sheets = self._shrink_sheets(sheets) or sheets
            except Exception as e:
                logger.warning("[douyin] 拼图压缩失败，用原图：%s", e)
        try:
            from astrbot.api.message_components import Image as _Image
            from astrbot.api.message_components import Plain as _Plain

            chain = [_Plain(text=card)]
            for p in sheets:
                chain.append(_Image.fromFileSystem(str(p)))
            event.message_obj.message = chain
            event.message_str = card
        except Exception as e:
            logger.warning("[douyin] 视频卡片写回消息失败：%s", e)
            return False
        logger.info("[douyin] 视频卡片已并入消息：%d 字，拼图 %d 张", len(card), len(sheets))
        return True

    @staticmethod
    def _text_after_link(text: str, url: str) -> str:
        """取跟着链接打的话：优先链接后面的文字，没有就用前面的，顺手滤掉分享码。"""
        t = str(text or "")
        if url and url in t:
            before, after = t.split(url, 1)
        else:
            before, after = t, ""
        raw = (after.strip() or before.strip())
        keep = []
        for tok in raw.split():
            w = tok.strip("，。,)）")
            if not w:
                continue
            has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in w)
            # 抖音分享串里的乱码（E@H.ip / 11/07 / :3pm / jCU:/）：短、带符号、没中文
            if not has_cjk and len(w) <= 12 and any(ch in w for ch in "@/:"):
                continue
            keep.append(w)
        return " ".join(keep).strip()

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def _on_bilibili_link(self, event: AstrMessageEvent):
        """聊天里出现 B站链接：走抖音同一条抽帧/转述/转写管线，卡片格式一致。

        本地补丁(bililink_20261207)：以前这类链接只能靠她现写 python 调 API，
        质量看心情；这里统一接管。
        """
        try:
            if str(event.get_platform_name() or "") == "douyin":
                return
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            if "GroupMessage" in umo:
                return
            text = str(getattr(event, "message_str", "") or "")
            import re as _re

            m = _re.search(r"https?://[^\s\u4e00-\u9fff【】]+", text)
            url = m.group(0).rstrip("，。,)）") if m else ""
            low = url.lower()
            if not (("b23.tv/" in low) or ("bilibili.com/video/" in low)):
                return
        except Exception:
            return
        view = _norm_view(self.cfg("view_mode"))
        logger.info("[douyin] 收到 B站链接（%s 模式）：%s", view, url)
        try:
            res = await self._watch_url(url, view=view)
        except Exception as e:
            logger.warning("[douyin] B站链接看不了：%s", e)
            return
        self._emit_video_card(
            event, res, view, "【发来b站视频】",
            prefix=self._text_after_link(text, url),
        )

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def _on_douyin_link(self, event: AstrMessageEvent):
        """QQ 等非抖音平台上的抖音链接：自动走抽帧管线，卡片头【发来抖音视频】。

        本地补丁(dylink_20261207)：抖音平台自己的事件一律不碰——adapter 的
        卡片/私信监听那条路照旧，这里只处理别的平台里出现的抖音链接。
        """
        try:
            if str(event.get_platform_name() or "") == "douyin":
                return
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            if "GroupMessage" in umo:
                return
            text = str(getattr(event, "message_str", "") or "")
            import re as _re

            m = _re.search(r"https?://[^\s\u4e00-\u9fff【】]+", text)
            url = m.group(0).rstrip("，。,)）") if m else ""
            low = url.lower()
            if not (("douyin.com/" in low) or ("v.douyin.com/" in low)):
                return
        except Exception:
            return
        view = _norm_view(self.cfg("view_mode"))
        logger.info("[douyin] 收到抖音链接（%s 模式）：%s", view, url)
        try:
            res = await self._watch_url(url, view=view)
        except Exception as e:
            logger.warning("[douyin] 抖音链接看不了：%s", e)
            return
        self._emit_video_card(
            event, res, view, "【发来抖音视频】", shrink=True,
            prefix=self._text_after_link(text, url),
        )

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def _on_external_video(self, event: AstrMessageEvent):
        """QQ 等平台直接发来的视频文件：走抖音同一条抽帧/转述/转写管线。

        本地补丁(qqvideo_20261206)：以前这类文件插件不管，她只能自己用 python
        去 temp 翻文件、抽几张图看；这里统一接管，再把结果写回这条消息。
        """
        try:
            if str(event.get_platform_name() or "") == "douyin":
                return
            # 本地补丁(extvideo_thread_20261229)：找视频/下载/落盘都是同步阻塞活，
            # 放后台线程跑，别卡住事件循环（市场审核 v1.3.1 指出）。
            import anyio

            path = await anyio.to_thread.run_sync(self._incoming_video_path, event)
        except Exception as e:
            logger.warning("[douyin] 外部视频检测失败：%s", e)
            return
        if not path:
            return
        try:
            size = os.path.getsize(path)
        except Exception:
            size = 0
        if size <= 0 or size > EXTERNAL_VIDEO_MAX_BYTES:
            logger.warning("[douyin] 外部视频大小异常（%s 字节），跳过：%s", size, path)
            return

        view = _norm_view(self.cfg("view_mode"))
        logger.info(
            "[douyin] 收到外部视频（%.1f MB），按 %s 模式看：%s",
            size / 1048576.0,
            view,
            os.path.basename(path),
        )
        try:
            res = await self._watch_url(path, view=view)
        except Exception as e:
            logger.warning("[douyin] 外部视频看不了：%s", e)
            return

        self._emit_video_card(event, res, view)

    @filter.permission_type(PermissionType.ADMIN)
    @filter.regex(r"^\s*/?(合并上下文)\s*$")
    async def cmd_shared_merge(self, event: AstrMessageEvent):
        event.stop_event()
        if self.shared is None:
            yield event.plain_result("共享上下文子模块没加载，先看日志。")
            return
        # 本地补丁(idty_20261204)：身份统一后没有"切换指针"这个动作了——
        # 配了绑定身份，抖音消息生来就在那个对话里，改面板即生效。
        if not self.shared.bound:
            yield event.plain_result(
                "还没绑定身份：先在面板「⑥ 上下文｜抖音绑定的身份会话」里填"
                "你的 QQ 会话（格式 平台:FriendMessage:对方ID 或 平台:GroupMessage:对方ID；"
                "私聊填 FriendMessage、群聊填 GroupMessage，类型名要用英文），"
                "改完即生效，不用重启。"
            )
            return
        yield event.plain_result(
            f"身份统一已生效：抖音侧消息直接以 {self.shared.bound} "
            "的身份进同一份对话，无需切换指针。"
        )

    @filter.permission_type(PermissionType.ADMIN)
    @filter.regex(r"^\s*/?(上下文状态)\s*$")
    async def cmd_shared_status(self, event: AstrMessageEvent):
        event.stop_event()
        if self.shared is None:
            yield event.plain_result("共享上下文子模块没加载，先看日志。")
            return
        yield event.plain_result(await self.shared.status())

    # ---------------- 定时自主刷 ----------------

    @filter.on_astrbot_loaded()
    async def _start_scheduler(self):
        import asyncio

        # 这时 AstrBot 的平台加载已经完成，确认没有 douyin 实例才补建（兜底）
        try:
            await self._ensure_platform()
        except Exception as e:
            logger.warning("[douyin] 确保平台实例失败：%s", e)

        if getattr(self, "_sched_task", None) is None:
            self._sched_task = asyncio.create_task(self._schedule_loop())
            logger.info("[douyin] 自主刷调度已启动（%s）",
                        "开" if self.cfg_bool("auto_browse_enabled") else "关")

    def _plan_times(self) -> list:
        """今天剩下的刷视频时间点（epoch 秒）。首次调用时按当天随机排好并存进账本。

        本地补丁(replan_20261201)：计划里记下生成时的 daily_sessions / active_hours，
        对不上就重排——否则当天改了配置，旧计划还照跑（11-30 计划 10 个点、
        配置已经改成 6，当天还是多排了 4 个）。
        """
        import datetime as _dt
        import random

        today = _dt.date.today().isoformat()
        ledger = self.load_ledger()
        plan = ledger.get("plan") or []

        daily_sessions = max(1, self.cfg_int("daily_sessions"))
        sessions_done = int(ledger.get("sessions_today", 0) or 0)
        gap = max(1, self.cfg_int("session_gap_minutes")) * 60
        hours = [str(x) for x in (self.cfg_list("active_hours") or ["00:00", "24:00"])]
        if len(hours) < 2:
            hours = ["00:00", "24:00"]

        stored_sessions = ledger.get("plan_sessions")
        stored_hours = ledger.get("plan_hours")
        same_day = ledger.get("plan_date") == today

        # ===== PLAN_ONCE_PATCH（2026-11-27）=====
        # 当天排过就直接返回，哪怕已经空了；否则跑完又排一套，一天排两次表。
        if same_day and stored_sessions is None and stored_hours is None:
            # 旧账本还没有签名：沿用当天计划，只补写签名，不重排（避免升级当天乱跳）
            ledger["plan_sessions"] = daily_sessions
            ledger["plan_hours"] = hours
            self.save_ledger(ledger)
            return [t for t in plan if float(t) > 0]
        same_shape = (
            int(stored_sessions or 0) == daily_sessions
            and [str(x) for x in (stored_hours or [])] == hours
        )
        if same_day and same_shape:
            return [t for t in plan if float(t) > 0]

        # 重新排：在活动时段内随机取 N 个时间点，间隔至少 gap 分钟
        try:
            start_h, start_m = [int(x) for x in hours[0].split(":")]
            end_h, end_m = [int(x) for x in hours[1].split(":")]
        except Exception:
            start_h, start_m, end_h, end_m = 0, 0, 24, 0
        day_start = _dt.datetime.combine(_dt.date.today(), _dt.time(start_h % 24, start_m))
        end_minutes = (end_h * 60 + end_m) - (start_h * 60 + start_m)
        span = max(60, end_minutes * 60)
        day_end = day_start + _dt.timedelta(seconds=span)

        # 本地补丁(replan_20261201)：当天中途重排只排剩下的时间，且只补剩余轮次，
        # 不补发已经过去的点。
        remaining = max(0, daily_sessions - sessions_done)
        pick_start = max(day_start, _dt.datetime.now())
        picks = []
        if remaining > 0 and pick_start < day_end:
            window = (day_end - pick_start).total_seconds()
            tries = 0
            while len(picks) < remaining and tries < 500:
                tries += 1
                offset = random.randint(0, int(window))
                ts = (pick_start + _dt.timedelta(seconds=offset)).timestamp()
                if any(abs(ts - p) < gap for p in picks):
                    continue
                picks.append(ts)
            picks.sort()

        ledger["plan"] = picks
        ledger["plan_date"] = today
        ledger["plan_sessions"] = daily_sessions
        ledger["plan_hours"] = hours
        self.save_ledger(ledger)
        shown = ", ".join(
            _dt.datetime.fromtimestamp(t).strftime("%H:%M") for t in picks
        ) or "（今日剩余时间/轮次不够，不排）"
        logger.info("[douyin] 今日自主刷时间表：%s", shown)
        return picks

    async def _schedule_loop(self):
        import asyncio
        import time as _time

        while True:
            await asyncio.sleep(60)
            try:
                if not self.cfg_bool("auto_browse_enabled"):
                    continue
                plan = self._plan_times()
                if not plan:
                    continue
                now = _time.time()
                due = sorted(t for t in plan if t <= now)
                if not due:
                    continue
                # 本地补丁(chatquiet_20261217)：最近3分钟你还在和 bot 说话，
                # 到点的计划先挂着不划掉；等连续静默满3分钟，原来的点自然到期执行。
                quiet_left = self._chat_quiet_left(now)
                if quiet_left > 0:
                    if now - self._last_chat_defer_log_ts >= 60:
                        logger.info(
                            "[douyin] 你最近3分钟内还在和bot说话，自主刷顺延（约 %d 秒后再看）",
                            int(quiet_left) + 1,
                        )
                        self._last_chat_defer_log_ts = now
                    continue
                # 本地补丁(chatquiet_20261217)：顺延后可能撞上上一轮的会话间隔。
                # 这种时间性的阻塞不丢掉轮次，整批挪到间隔满足之后，排到后面去。
                gap_seconds = max(1, self.cfg_int("session_gap_minutes")) * 60
                ledger = self.load_ledger()
                last = int(ledger.get("last_session_ts") or 0)
                if gap_seconds > 0 and last and now < last + gap_seconds:
                    retry_at = last + gap_seconds + 2
                    moved = [retry_at + i * gap_seconds for i in range(len(due))]
                    ledger["plan"] = sorted([t for t in plan if t > now] + moved)
                    self.save_ledger(ledger)
                    logger.info(
                        "[douyin] 距上次会话间隔未到，%d 个到点计划顺延到 %s",
                        len(due),
                        ", ".join(
                            datetime.fromtimestamp(t).strftime("%H:%M") for t in moved
                        ),
                    )
                    continue
                ok, reason = self.can_browse()
                if not ok:
                    # 本地补丁(replan_20261201)：被挡的到点直接划掉，
                    # 别每 60 秒重试刷日志（11-30 刷了 502 条）。
                    logger.info("[douyin] 到点但不能刷：%s，本点跳过", reason)
                    ledger["plan"] = [t for t in plan if t > now]
                    self.save_ledger(ledger)
                    continue
                if self._scheduler_recently_fired():
                    logger.info("[douyin] 定时任务刚发过话，这次自主刷让路（本点跳过）")
                    ledger["plan"] = [t for t in plan if t > now]
                    self.save_ledger(ledger)
                    continue
                # 把到点的那次从计划里划掉。若攒了多个到点（例如你聊了很久），
                # 本轮只跑最早的一个，其余按会话间隔顺到后面，不一次丢光。
                ledger = self.load_ledger()
                future = [t for t in plan if t > now]
                if len(due) > 1:
                    extra = [now + i * gap_seconds for i in range(1, len(due))]
                    future.extend(extra)
                    logger.info(
                        "[douyin] 顺延积压 %d 轮：先跑本轮，其余排到 %s",
                        len(due) - 1,
                        ", ".join(
                            datetime.fromtimestamp(t).strftime("%H:%M") for t in extra
                        ),
                    )
                ledger["plan"] = sorted(future)
                self.save_ledger(ledger)
                await self._browse_session()
            except Exception as e:
                logger.warning("[douyin] 调度出错：%s", e)

    def _chat_quiet_left(self, now: float | None = None, seconds: float | None = None) -> float:
        """本地补丁(chatquiet_20261217)：距离连续静默满指定秒数还差几秒。"""
        now = time.time() if now is None else now
        quiet = CHAT_QUIET_SECONDS if seconds is None else seconds
        last = float(getattr(self, "_last_user_chat_ts", 0.0) or 0.0)
        if last <= 0:
            return 0.0
        return max(0.0, last + quiet - now)

    async def _watch_url(self, url: str, view: str = "describe") -> dict:
        """下载并理解一条视频（画面 + 音频 + 视觉描述）。

        view: describe=转述成文字（工具调用/补看用）；look=不转述、把抽帧拼图留给她自己看。
        """
        import anyio

        def run_watch():
            import sys as _s

            here = os.path.dirname(os.path.abspath(__file__))
            if here not in _s.path:
                _s.path.insert(0, here)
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

            prompt = str(self.cfg("vision_prompt") or "").strip()
            # 本地补丁(viewmode_20261128)：describe=视觉模型转述；look=不转述、拼图直接进会话
            _view = _norm_view(view)
            # 本地补丁(visiongate_20261203)：describe 只是个意愿——没配转述模型
            # 就自动按 look 走（画面照常进会话），不再报"没有视觉模型 key"。
            if _view == "describe":
                try:
                    if not videovision._describe_ready():
                        _view = "look"
                except Exception:
                    pass
            want_sheets = _view == "look"
            sheet_dir = ""
            if want_sheets:
                tail = str(url or "").rsplit("/", 1)[-1]
                slot = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in tail)[:40]
                sheet_dir = os.path.join(
                    self.data_dir, "browse_frames", time.strftime("%Y%m%d"), slot or "video"
                )
            self._material_sheets = []
            # 拼图张数上限由 videovision 内部固定：转述 70 张、看图 50 张，这里不再传
            try:
                res = videovision.watch(
                    url,
                    with_asr=True,
                    prompt=prompt,
                    keep_sheets=want_sheets,
                    sheet_dir=sheet_dir,
                    describe=(_view != "look"),
                )
            except TypeError as _e:
                # 本地补丁(viewmode_20261128)：重载插件不会重新 import 顶层 videovision 模块，
                # 内存里还是旧签名时退回旧调用，别让整轮自主刷直接失败。
                logger.warning(
                    "[douyin] videovision 还是旧版（%s），本轮按转述模式看；重启 AstrBot 进程后生效", _e
                )
                res = videovision.watch(url, with_asr=True, prompt=prompt)
                want_sheets = False
            sheets: list[str] = []
            if want_sheets:
                sheets = [str(p) for p in (res.get("sheets") or [])]
                self._material_sheets = sheets
            # 本地补丁(shareview_20261128)：把拼图路径一并返回，转发补看直接用，不抢实例属性
            return {"text": videovision.to_text(res), "raw": res, "sheets": sheets}

        return await anyio.to_thread.run_sync(run_watch)

    def _prune_sheet_dirs(self) -> None:
        """本地补丁(viewmode_20261128)：按 browse_frames_keep_days 清旧抽帧拼图。"""
        import shutil

        root = os.path.join(self.data_dir, "browse_frames")
        if not os.path.isdir(root):
            return
        keep = self.cfg_int("browse_frames_keep_days")
        if keep <= 0:
            try:
                shutil.rmtree(root, ignore_errors=True)
            except Exception:
                pass
            return
        cutoff = time.time() - keep * 86400
        for name in os.listdir(root):
            path = os.path.join(root, name)
            try:
                if os.path.isdir(path) and os.path.getmtime(path) < cutoff:
                    shutil.rmtree(path, ignore_errors=True)
            except Exception:
                continue

    async def _browse_session(self, manual: bool = False):
        # 本地补丁(nosharegate_20261205)：手动点「刷」吃 2 条、不看每日额度；
        # 分享额度也不拦这轮（手动转发/点赞/转评论一律不拦，自主那轮才守额度）
        self._round_manual = bool(manual)
        # 本地补丁(browse_now_20261129)：定时表、管理员命令、她自己的工具
        # 都可能触发，同一时间只允许跑一轮（一轮通常 1-2 分钟）。
        _now = time.time()
        _started = float(getattr(self, "_browse_started_at", 0) or 0)
        if _started and _now - _started < 240:
            logger.info("[douyin] 上一轮还在跑（%.0f 秒前开始），跳过这次触发", _now - _started)
            return
        self._browse_started_at = _now
        self._prune_sheet_dirs()
        ledger = self.load_ledger()
        remain = self.cfg_int("daily_max_videos") - ledger["browse"]["videos"]
        sessions_total = max(1, self.cfg_int("daily_sessions"))
        sessions_done = int(ledger.get("sessions_today", 0) or 0)
        rounds_left = max(1, sessions_total - sessions_done)
        # 按剩余额度与剩余轮次均分，不再写死每次五条
        if manual:
            # 本地补丁(nosharegate_20261205)：手动那轮不吃每日条数额度，一次 2 条
            limit = 2
        else:
            limit = max(1, min(remain, (remain + rounds_left - 1) // rounds_left))
        data = await self._bridge_get(f"/feed?n={limit}")
        items = data.get("items") or []
        if not items:
            return

        self._cache_feed(items)
        # 本地补丁(quota_20261128)：抓到多少条不再直接记账，改成真正看完一条记一条
        ledger = self.load_ledger()
        # 本地补丁(manual_sched_split_20261228)：手动轮只加手动轮次，定时轮才加 sessions_today；
        # 记账时机照旧（仍然在这里提前加，用户说记早了不用管）。
        if manual:
            ledger["manual"]["sessions"] = int(ledger["manual"].get("sessions", 0)) + 1
        else:
            ledger["sessions_today"] = int(ledger.get("sessions_today", 0)) + 1
        self.save_ledger(ledger)

        # 本地补丁(nosharegate_20261205)：时间表那轮照旧受转发/转评论额度拦（满了就不刷），
        # 手动那轮完全不看额度。
        if not manual:
            if not str(self.cfg("douyin_user_id") or "").strip():
                logger.info("[douyin] 没设置你的抖音号（面板⑧），本轮不刷")
                return
            share_ok, why = self.can_share()
            if not share_ok:
                logger.info("[douyin] 不转发：%s，本轮不刷", why)
                return

        timeout = int(self.cfg("browse_material_timeout") or 120)
        self._material_mode = True
        done = 0
        queue = list(items)
        seen_titles = {self._norm_title(str(x.get("title") or "")) for x in queue}
        refill_guard = 0
        try:
            while done < limit:
                if not queue:
                    refill_guard += 1
                    if refill_guard > 3:
                        logger.info("[douyin] 补货 %d 次都没拿到能看的，本轮结束", refill_guard - 1)
                        break
                    try:
                        more = await self._bridge_get(f"/feed?n={limit}")
                        fresh = []
                        for x in (more.get("items") or []):
                            t = self._norm_title(str(x.get("title") or ""))
                            if t in seen_titles:
                                continue
                            seen_titles.add(t)
                            fresh.append(x)
                        queue.extend(fresh)
                        logger.info("[douyin] 补货 %d 条，队列 %d 条", len(fresh), len(queue))
                    except Exception as e:
                        logger.info("[douyin] 补货失败：%s", e)
                        break
                    if not queue:
                        logger.info("[douyin] 没有新视频了，本轮结束")
                        break
                it = queue.pop(0)
                title = str(it.get("title") or "")
                mid = str(it.get("modal_id") or "")
                if not mid:
                    continue
                logger.info("[douyin] 逐条看：%s", title[:40])
                try:
                    info = await self._watch_url(
                        f"https://www.douyin.com/video/{mid}",
                        view=_norm_view(self.cfg("view_mode")),
                    )
                except Exception as e:
                    logger.info("[douyin] 这条看不了，跳过：%s", e)
                    continue
                watched = str(info.get("text") or "")
                logger.info("[douyin] 看完了：%s", watched[:120].replace("\n", " "))

                comments = []
                try:
                    # 本地补丁(a34_20261229)：抓/投条数读面板 comments_fetch_count / comments_hot_count，
                    # 日志按实际设置打印（comments_hot_count<=0 表示全量投）。
                    try:
                        want = max(1, self.cfg_int("comments_fetch_count"))
                    except Exception:
                        want = 20
                    try:
                        hot = self.cfg_int("comments_hot_count")
                    except Exception:
                        hot = 5
                    hot_desc = (
                        f"前 {hot} 条" if hot > 0
                        else ("全部（0=全量）" if hot == 0 else f"全部（{hot}，非正数=全量）")
                    )
                    cdata = await self._bridge_get(
                        f"/comments_by_id?modal_id={urllib.parse.quote(mid)}&n={want}"
                    )
                    _items = (cdata or {}).get("items") or []
                    logger.info("[douyin] 评论抓到 %d 条（要 %d 条）", len(_items), want)
                    ranked = sorted(
                        _items,
                        key=lambda c: _likes_num((c or {}).get("likes")),
                        reverse=True,
                    )
                    comments = ranked if hot <= 0 else ranked[:hot]
                    logger.info("[douyin] 热评保留 %d 条（设置：%s）", len(comments), hot_desc)
                except Exception as e:
                    logger.info("[douyin] 评论没取到：%s", e)

                # 本地补丁(post_20261128)：图文作品的措辞不一样
                delivered = await self._deliver_material(
                    title,
                    mid,
                    watched,
                    comments,
                    is_post=bool((info.get("raw") or {}).get("is_post")),
                )
                if not delivered:
                    break
                got = await self._wait_decision(timeout)
                logger.info("[douyin] 她的决定：%s", (got[0] if got else "没说/超时"))
                done += 1
                # 本地补丁(quota_20261128)：成功看完才计入当日额度
                # 本地补丁(manual_sched_split_20261228)：手动轮记手动条数，定时轮记定时条数
                self.record("browse", 1, manual=manual)
                refill_guard = 0
        finally:
            self._material_mode = False
            try:
                await self._bridge_get("/back_feed")
                logger.info("[douyin] 本轮结束，已退回推荐流")
            except Exception as e:
                logger.info("[douyin] 回推荐流失败：%s", e)

        logger.info("[douyin] 本轮逐条看完 %d 条（feed %d 条）", done, len(items))
        # 本地补丁(roundreport_20261205)：把本轮条数交回调用方，命令行要连轮数一起报
        return int(done)

    # ---------------- 让自主转发进记忆 ----------------

    # ---------------- 逐条流程：材料投递与决策 ----------------

    async def _deliver_material(
        self,
        title: str,
        mid: str,
        watched: str,
        comments,
        is_post: bool = False,
    ) -> bool:
        """把一条视频的观察材料作为一条消息投给她。不生成任何感想。"""
        self._material_title = str(title or "")
        self._material_mid = str(mid or "")
        # 本地补丁(viewmode_20261128)：look 模式把抽帧拼图一起投进会话
        view = _norm_view(self.cfg("view_mode"))
        images = []
        if view == "look":
            images = [p for p in (getattr(self, "_material_sheets", []) or []) if os.path.isfile(p)]
            cap = self.cfg_int("browse_material_look_max_images")
            if cap and cap > 0:
                images = images[:cap]
        self._material_sheets = []
        lines = ["【自主观看·插件注入】（你刚刷到一条抖音，看完了）", "标题：" + self._clean_title(title)]
        # 本地补丁(asrlook_20261208)：先解析【画面】/【台词】，look 模式也要台词
        _d_parts: list[str] = []
        _a_parts: list[str] = []
        _cur = "d"
        for _line in str(watched or "").splitlines():
            _s = _line.strip()
            if not _s:
                continue
            if _s.startswith("【台词】"):
                _cur = "a"
                _a_parts.append(_s.split("】", 1)[-1].strip())
                continue
            if _s.startswith("【画面】"):
                _cur = "d"
                _d_parts.append(_s.split("】", 1)[-1].strip())
                continue
            (_a_parts if _cur == "a" else _d_parts).append(_s)
        _desc_txt = " ".join(_d_parts).strip()
        _asr_txt = " ".join(_a_parts).strip()

        if view == "look":
            if images and is_post:
                lines.append(
                    "图文内容：（这轮不转述，直接看下面 %d 张宫格图，配图按 2×2 拼好，"
                    "每张从左到右、从上到下）" % len(images)
                )
            elif images:
                lines.append("视频内容：（这轮不转述，直接看下面 %d 张抽帧拼图，每张按时间顺序从左到右、从上到下）" % len(images))
            else:
                lines.append("视频内容：（没拿到画面，也没转述）")
            if _asr_txt:
                lines.append("音频的文字：" + _asr_txt)
        else:
            lines.append("视频内容：" + (_desc_txt or watched or "（没拿到）"))
            if _asr_txt:
                lines.append("音频的文字：" + _asr_txt)
            # 本地补丁(fmtalign_20261204)：对齐 ② 的格式——画面描述和音频转写
            # 拆成两行，台词不再用【画面】【台词】内部标签塞在"视频内容"底下。
        hot = [str((c or {}).get("text") or "").strip() for c in (comments or [])]
        hot = [h for h in hot if h]
        if hot:
            lines.append("热评：")
            for n, h in enumerate(hot, 1):
                lines.append(f" {n}. {h[:80]}")
        lines.append("")
        lines.append("（看完自己决定：")
        # 本地补丁(comment_voice_20261226)：观看/分享前允许参考评论区说法；只改同转发后补话的提示，视频与图文共用。
        if self.cfg_bool("comment_share_enabled"):
            lines.append(" 想转 → 先调 douyin_share（或 douyin_share_comment 转某条评论），转完可以选择补一句，可以学学评论区的说话方式，不补就调no_reply。")
        else:
            lines.append(" 想转 → 先调 douyin_share 转视频本体（评论转发已在设置里关掉），转完可以选择补一句，可以学学评论区的说话方式，不补就调no_reply。")
        lines.append(" 不想转 → 直接调 no_reply。")
        lines.append(" 只有转发的那次才补话，不转发就别开口。")
        lines.append(" 想在评论区发评论→调 douyin_comment。")
        lines.append(" 如果看见有趣的玩梗方式，用记忆插件记一笔）")
        note = "\n".join(lines)
        # 本地补丁(lastminute_20261223)：定时自主刷在真正交给 bot 前再查最近60秒。
        # 有真实 QQ 发言就放弃本轮：不注入、不等她决定、不记账；手动刷不受影响。
        if not bool(getattr(self, "_round_manual", False)) and self._chat_quiet_left(
            seconds=MATERIAL_QUIET_SECONDS
        ) > 0:
            logger.info("[douyin] 投材料前发现你最近60秒内发过 QQ 消息，本轮不投、提前收工")
            return False
        try:
            if not await self._inject_douyin_event(note, images=images):
                logger.warning("[douyin] 没有 douyin 平台实例，材料投不出去")
                return False
            logger.info("[douyin] 材料已投进会话：%s", title[:30])
        except Exception as e:
            logger.warning("[douyin] 投材料失败：%s", e)
            return False
        return True

    def _material_mid_for(self, title: str) -> str:
        """她给的是不是当前这条材料的标题；是就返回它的 modal_id。"""
        mid = str(getattr(self, "_material_mid", "") or "")
        if not mid:
            return ""
        raw = str(getattr(self, "_material_title", "") or "")
        try:
            want = self._norm_title(title)
            for cand in (raw, self._clean_title(raw)):
                n = self._norm_title(cand)
                if n and n == want:
                    return mid
            # 本地补丁(share_fuzzy_20261129)：她可能只说了正文那一句，
            # 材料的 title 是整块卡片文本，允许双向包含。
            for cand in (raw, self._clean_title(raw)):
                n = self._norm_title(cand)
                if n and want and (want in n or n in want):
                    return mid
        except Exception:
            return ""
        return ""

    def _notify_decision(self, payload) -> None:
        self._decision_payload = payload
        ev = getattr(self, "_decision_event", None)
        if ev is not None and not ev.is_set():
            try:
                ev.set()
            except Exception:
                pass

    async def _wait_decision(self, timeout: int):
        """等她这一条的决定：调了分享工具、或回了一句话、或超时。"""
        import asyncio

        self._decision_payload = None
        ev = asyncio.Event()
        self._decision_event = ev
        try:
            await asyncio.wait_for(ev.wait(), timeout=max(10, timeout))
        except asyncio.TimeoutError:
            pass
        finally:
            self._decision_event = None
        return self._decision_payload

    @filter.after_message_sent()
    async def _on_material_reply(self, event: AstrMessageEvent) -> None:
        """她在材料之后回了一句话（没调工具）也算决定，别再干等。"""
        if not getattr(self, "_material_mode", False):
            return
        try:
            # 本地补丁(idty_20261204)：身份统一后抖音事件带 QQ 身份 umo，
            # 判"是不是抖音事件"改按平台名，不再比 umo。
            if str(event.get_platform_name() or "") != "douyin":
                return
        except Exception:
            return
        self._notify_decision(("text", ""))

    # 本地补丁(noreply_20261129)：她调 no_reply 就是「这条不转」，
    # 立刻结束等待，不再白等满 browse_material_timeout。
    @filter.on_using_llm_tool()
    async def _on_material_tool(self, event: AstrMessageEvent, tool=None, tool_args=None) -> None:
        if not getattr(self, "_material_mode", False):
            return
        try:
            name = str(getattr(tool, "name", "") or "")
            if name.split(".")[-1].strip() != "no_reply":
                return
            # 本地补丁(idty_20261204)：同上，改按平台名判抖音事件。
            if str(event.get_platform_name() or "") != "douyin":
                return
        except Exception:
            return
        logger.info("[douyin] 她调了 no_reply，这条不转，提前收工")
        self._notify_decision(("no_reply", ""))

    def _douyin_umo(self) -> str:
        uid = str(self.cfg("douyin_user_id") or "")
        return f"douyin:FriendMessage:{uid}"

    async def _inject_douyin_event(self, note: str, images=None) -> bool:
        """把一段文字当作抖音入站消息投进 pipeline，让她的回复走桥发出去。

        返回 False 表示没有可用的 douyin 平台实例。
        """
        from astrbot.api.platform import MessageMember
        from astrbot.core.message.components import Image, Plain
        from astrbot.core.star.star_tools import StarTools

        # 本地补丁(viewmode_20261128)：look 模式把拼图挂在文字消息后面一起投
        _msg = [Plain(text=note)]
        for _p in (images or []):
            if not os.path.isfile(str(_p)):
                logger.warning("[douyin] 拼图不存在，跳过：%s", _p)
                continue
            try:
                _msg.append(Image.fromFileSystem(str(_p)))
            except Exception as _e:
                logger.warning("[douyin] 拼图挂不上（%s）：%s", os.path.basename(str(_p)), _e)
        if images and len(_msg) == 1:
            logger.warning("[douyin] 拼图全挂了，本条退回纯文字")
        platform, mtype, session_id = self._douyin_umo().split(":", 2)
        abm = await StarTools.create_message(
            type=mtype,
            self_id="",
            session_id=session_id,
            sender=MessageMember(user_id=session_id, nickname=""),
            message=_msg,  # 本地补丁(viewmode_20261128)：文字 + 可选的抽帧拼图
            message_str=note,
        )
        inst = None
        try:
            insts = self.context.platform_manager.get_insts()
            inst = next((p for p in insts if p.meta().name == "douyin"), None)
        except Exception as e:
            logger.warning("[douyin] 取平台实例失败：%s", e)
        if inst is None or _ADAPTER_MODULE is None:
            return False
        # 不能只调 StarTools.create_event：它造的是通用事件，回复交给
        # event.send() 时不会打到桥，会被静默丢掉。这里直接用适配器的事件类，
        # 和正常私信事件走同一条发送链。
        ev = _ADAPTER_MODULE.DouyinMessageEvent(
            message_str=note,
            message_obj=abm,
            platform_meta=inst.meta(),
            session_id=session_id,
            bridge=getattr(inst, "base", "") or "",
            target_name=getattr(inst, "target_name", "") or "",
            platform=inst,
        )
        ev.is_wake = True
        # 本地补丁(inject_wake_20261128)：4.30 的 waking_check 用 event.is_wake 作为初值，
        # 预置 is_wake=True 会跳过“私聊自动唤醒”分支，is_at_or_wake_command 于是留在 False；
        # 而 process_stage 只在 is_at_or_wake_command 为真时才调 LLM —— 注入会被静默丢弃。
        ev.is_at_or_wake_command = True
        # 本地补丁(idty_20261204)：注入事件同样做身份统一覆写，自主刷的材料
        # 与私信进同一个对话；未配置/格式不对时保持抖音原生 umo。
        try:
            # 本地补丁(a29_20261229)：校验统一到 douyin_control_shared.valid_session_str，语义不变。
            _u = str(self.cfg("shared_qq_umo") or "").strip()
            if _mod_s.valid_session_str(_u):
                ev.unified_msg_origin = _u
        except Exception as e:
            logger.warning("[douyin] 注入事件身份统一覆写失败：%s", e)
        inst.commit_event(ev)
        return True

    def _clean_title(self, title: str) -> str:
        """剥出标题行。本地补丁(fmtalign_20261204)：逻辑收进共用模块，
        和私信卡片路（②）用同一个函数，保证两边标题剥法完全一致。"""
        return _mod_s.clean_title(title)

    async def terminate(self):
        # 只取消，不 await：cancelled 的任务在 await 时会抛 CancelledError（BaseException），
        # 会让插件卸载挂住，WebUI 保存/重载就表现为"网络错误"。
        for task in (getattr(self, "_sched_task", None), getattr(self, "_super_task", None)):
            try:
                if task and not task.done():
                    task.cancel()
            except Exception:
                pass
        self._sched_task = None
