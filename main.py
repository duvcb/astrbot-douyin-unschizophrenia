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
# 本地补丁(bridge_proto_20270102)：/health 协议版本握手。
# 新版桥在 /health 返回 api_version；缺少该字段的旧桥没有整轮占用牌接口，
# 不能只看 HTTP 200 就当可用。高于当前要求视为兼容（给未来留余地）。
_BRIDGE_API_VERSION = 2
_BRIDGE_HEALTH_SERVICE = "douyin-bridge"


def _bridge_health_compatible(data, required=None) -> bool:
    """桥 /health 是否兼容：ok 必须严格为 True，api_version 必须是不带 bool 的整数且 >= 要求。"""
    if required is None:
        required = _BRIDGE_API_VERSION
    if not isinstance(data, dict) or data.get("ok") is not True:
        return False
    ver = data.get("api_version")
    if isinstance(ver, bool) or not isinstance(ver, int):
        return False
    return ver >= required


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

# 本地补丁(profiles_20270101)：评论区路人用户画像子模块（互动回合、画像生成、只读面板数据）。
_CP_MODULE = None
try:
    import importlib.util as _ilu_cp

    _cp_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "comment_profiles.py")
    if os.path.isfile(_cp_path):
        _spec_cp = _ilu_cp.spec_from_file_location("douyin_comment_profiles_main", _cp_path)
        _m_cp = _ilu_cp.module_from_spec(_spec_cp)
        _spec_cp.loader.exec_module(_m_cp)
        _CP_MODULE = _m_cp
        logger.info("[douyin] 评论区用户画像子模块已加载")
except Exception as _e_cp:
    logger.warning("[douyin] 评论区用户画像子模块加载失败：%s", _e_cp)

# 本地补丁(video_notes_20270101)：视频备注子模块（备注持久化、作品输入解析、标题作者补全）。
_VN_MODULE = None
try:
    import importlib.util as _ilu_vn

    _vn_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "video_notes.py")
    if os.path.isfile(_vn_path):
        _spec_vn = _ilu_vn.spec_from_file_location("douyin_video_notes_main", _vn_path)
        _m_vn = _ilu_vn.module_from_spec(_spec_vn)
        _spec_vn.loader.exec_module(_m_vn)
        _VN_MODULE = _m_vn
        logger.info("[douyin] 视频备注子模块已加载")
except Exception as _e_vn:
    logger.warning("[douyin] 视频备注子模块加载失败：%s", _e_vn)

# 本地补丁(comment_history_20270102)：发言记录子模块（只记发送成功的评论/回复/@主人）。
_CH_MODULE = None
try:
    import importlib.util as _ilu_ch

    _ch_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "comment_history.py")
    if os.path.isfile(_ch_path):
        _spec_ch = _ilu_ch.spec_from_file_location("douyin_comment_history_main", _ch_path)
        _m_ch = _ilu_ch.module_from_spec(_spec_ch)
        _spec_ch.loader.exec_module(_m_ch)
        _CH_MODULE = _m_ch
        logger.info("[douyin] 发言记录子模块已加载")
except Exception as _e_ch:
    logger.warning("[douyin] 发言记录子模块加载失败：%s", _e_ch)

_VV_MT = {"mtime": 0.0}

# 本地补丁(pluginname_20261206)：插件名按安装目录名取，不写死——
# 注册名、StarTools 数据目录、配置文件都跟着它走；打包版目录是
# astrbot_douyin_unschizophrenia，本地开发是 astrbot_plugin_douyin_control。
PLUGIN_NAME = os.path.basename(os.path.dirname(os.path.abspath(__file__)))
VERSION = "1.3.3"

DEFAULTS = {
    "comment_share_enabled": True,
    "comment_reply_enabled": True,
    "comment_poll_interval": 60,
    "comment_daily_max": 20,
    "comment_gate_provider_id": "",
    "comment_profile_provider_id": "",
    "comment_bot_nickname": "",
    "comment_owner_sec_uid": "",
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
    "vision_primary_model": "",
    "vision_fallback_model": "",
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


# 本地补丁(comment_logging_20270102)：评论区发送成功日志的字段值只转义换行，保证一条日志一行。
def _comment_log_text(value) -> str:
    return str(value).replace("\r", "\\r").replace("\n", "\\n")


# 本地补丁(bridge_proto_20270102)：安全替换旧桥用的纯解析/判定助手，全部可离线测试。
def _parse_listening_pids(text, port, host="127.0.0.1"):
    """从 netstat -ano 文本里挑出正在监听目标端口/地址的 PID；非 LISTENING、PID 0 一律忽略。"""
    pids = []
    target_port = int(port)
    target_host = str(host or "127.0.0.1").strip().strip("[]").lower()
    if target_host == "localhost":
        wanted = {"127.0.0.1", "::1", "0.0.0.0", "::", "*"}
    else:
        wanted = {target_host, "0.0.0.0", "::", "*"}
    for raw in str(text or "").splitlines():
        parts = raw.split()
        if len(parts) < 5 or parts[0].upper() != "TCP":
            continue
        local, state, pid_text = parts[1], parts[3].upper(), parts[4]
        if state != "LISTENING" or not pid_text.isdigit():
            continue
        pid = int(pid_text)
        if pid <= 0:
            continue
        if local.startswith("["):
            end = local.rfind("]")
            if end < 0 or local[end + 1:end + 2] != ":":
                continue
            lhost, ptext = local[1:end], local[end + 2:]
        else:
            lhost, sep, ptext = local.rpartition(":")
            if not sep:
                continue
        if not ptext.isdigit() or int(ptext) != target_port:
            continue
        if lhost.lower() not in wanted:
            continue
        if pid not in pids:
            pids.append(pid)
    return pids


def _is_python_interpreter_token(token) -> bool:
    """命令行首个可执行文件名是否是 Python 解释器（python/pythonw/python3.x 等）。"""
    base = os.path.basename(str(token or "").strip().strip('"').strip("'")).lower()
    if base.endswith(".exe"):
        base = base[:-4]
    if not base.startswith("python"):
        return False
    rest = base[6:]
    if rest in ("", "w", "3", "3w"):
        return True
    if rest.startswith("3."):
        tail = rest[2:]
        if tail.endswith("w"):
            tail = tail[:-1]
        return bool(tail) and all(part.isdigit() for part in tail.split("."))
    return False


def _norm_windows_path(value) -> str:
    """规范化 Windows 路径：绝对化、解析目录联接/符号链接、统一分隔符、去引号、忽略大小写。"""
    import ntpath

    text = str(value or "").strip().strip('"').strip("'")
    path = ntpath.normpath(ntpath.abspath(text))
    # 本地补丁(bridge_proto_20270102)：AstrBot 的 venv 路径可能经目录联接，
    # 实际子进程命令行报的是目标路径；按最终物理路径比较，避免认不出自己的桥。
    try:
        path = ntpath.realpath(path)
    except Exception:
        pass
    return ntpath.normcase(path)


def _bridge_cmdline_matches(cmdline, expected_script) -> bool:
    """命令行是否确实是“Python 解释器执行 expected_script（绝对路径）”。不确定一律 False。"""
    import ntpath
    import shlex

    try:
        tokens = shlex.split(str(cmdline or ""), posix=False)
    except ValueError:
        return False
    tokens = [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'" else t for t in tokens]
    if len(tokens) < 2 or not _is_python_interpreter_token(tokens[0]):
        return False
    script = tokens[1]
    if not ntpath.isabs(script):
        return False
    try:
        return _norm_windows_path(script) == _norm_windows_path(expected_script)
    except Exception:
        return False


# 旧桥清理后的等待参数（纯内存常量，不新增用户配置）。
_BRIDGE_RECOVER_WAIT_ATTEMPTS = 20
_BRIDGE_RECOVER_WAIT_SECONDS = 0.5


@register(PLUGIN_NAME, "local", "抖音自主行为控制：上限、白名单、时段", VERSION, "")
class DouyinControl(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.context = context
        # 本地补丁(visionfollow_20270102)：让私信适配器也能按当前主对话模型看视频。
        if _ADAPTER_MODULE is not None:
            try:
                _ADAPTER_MODULE.set_runtime_context(context)
            except Exception as e:
                logger.warning("[douyin] 共享主对话视觉上下文失败：%s", type(e).__name__)
        self.config = config if isinstance(config, dict) else {}
        self.data_dir = StarTools.get_data_dir(PLUGIN_NAME)
        os.makedirs(self.data_dir, exist_ok=True)
        self._ledger_path = os.path.join(self.data_dir, "ledger.json")
        self._sched_task = None
        # 本地补丁(bridgediag_20270102)：桥诊断只读的内存状态，不新增配置或持久化文件。
        self._pw_install_state = "idle"
        self._pw_install_error = ""
        self._bridge_last_launch_at = 0.0
        self._bridge_last_launch_error = ""
        # 本地补丁(profiles_20270101)：评论区路人画像存储 + 后台总结任务表。
        self._comment_profiles_store = (
            _CP_MODULE.CommentProfileStore(self.data_dir) if _CP_MODULE is not None else None
        )
        # 本地补丁(video_notes_20270101)：视频备注存储（独立文件，不影响画像数据）。
        self._video_notes_store = (
            _VN_MODULE.VideoNoteStore(self.data_dir) if _VN_MODULE is not None else None
        )
        # 本地补丁(comment_history_20270102)：发言记录存储（独立文件，只由成功发送路径写入）。
        self._comment_history_store = (
            _CH_MODULE.CommentHistoryStore(self.data_dir) if _CH_MODULE is not None else None
        )
        self._comment_profile_tasks = {}
        try:
            self._register_comment_profile_apis()
        except Exception as e:
            logger.warning("[douyin] 注册抖音信息管理接口失败：%s", e)
        # 本地补丁(chatquiet_20261217)：最近一次真实 QQ 用户发言时间（epoch 秒）。
        self._last_user_chat_ts = 0.0
        self._last_chat_defer_log_ts = 0.0
        # 共享上下文（打标 + QQ/抖音共用对话）子模块实例
        self.shared = _SC_MODULE.SharedContext(self) if _SC_MODULE is not None else None
        # 本地补丁(dycleanup_20261204)：每天清理抖音材料 / 图片路径的子模块
        self._cleanup = _CL_MODULE.DouyinCleanup(self) if _CL_MODULE is not None else None
        logger.info("[douyin] 控制插件已加载，账本：%s", self._ledger_path)

    # ---------------- 评论区用户画像（本地补丁 profiles_20270101） ----------------

    def _register_comment_profile_apis(self):
        """给面板注册数据接口（走 AstrBotPluginPage 桥接；方法名保留兼容旧测试）。"""
        prefix = f"/{PLUGIN_NAME}"
        if _CP_MODULE is not None:
            self.context.register_web_api(
                f"{prefix}/comment_profiles",
                self._api_comment_profiles_list,
                ["GET"],
                "评论区用户画像列表（只读）",
            )
        # 本地补丁(video_notes_20270101)：视频备注接口（解析、保存、删除、列表）。
        if _VN_MODULE is not None:
            self.context.register_web_api(
                f"{prefix}/video_notes",
                self._api_video_notes_list,
                ["GET"],
                "视频备注列表",
            )
            self.context.register_web_api(
                f"{prefix}/video_notes_resolve",
                self._api_video_notes_resolve,
                ["POST"],
                "解析抖音作品链接或编号",
            )
            self.context.register_web_api(
                f"{prefix}/video_notes_save",
                self._api_video_notes_save,
                ["POST"],
                "保存视频备注",
            )
            self.context.register_web_api(
                f"{prefix}/video_notes_delete",
                self._api_video_notes_delete,
                ["POST"],
                "删除视频备注",
            )
        # 本地补丁(comment_history_20270102)：发言记录接口（只读列表 + 删除；不提供面板新增）。
        _ch_reg = globals().get("_CH_MODULE")
        if _ch_reg is not None:
            self.context.register_web_api(
                f"{prefix}/comment_history",
                self._api_comment_history_list,
                ["GET"],
                "发言记录列表（只读）",
            )
            self.context.register_web_api(
                f"{prefix}/comment_history_delete",
                self._api_comment_history_delete,
                ["POST"],
                "删除一条发言记录",
            )

    async def _api_comment_profiles_list(self):
        from quart import jsonify

        store = getattr(self, "_comment_profiles_store", None)
        users = store.list_users() if store is not None else []
        return jsonify({"status": "success", "users": users})

    # ---------------- 视频备注接口（本地补丁 video_notes_20270101） ----------------

    def _video_notes_ready(self):
        _vn = globals().get("_VN_MODULE")
        store = getattr(self, "_video_notes_store", None)
        if _vn is None or store is None:
            return None, None
        return _vn, store

    @staticmethod
    def _video_notes_error(message: str):
        from quart import jsonify

        return jsonify({"status": "error", "message": message})

    async def _api_video_notes_list(self):
        from quart import jsonify

        _vn, store = self._video_notes_ready()
        if _vn is None or store is None:
            return self._video_notes_error("视频备注功能不可用")
        try:
            return jsonify({"status": "success", "notes": store.list_notes()})
        except Exception as e:
            logger.warning("[douyin] 读取视频备注列表失败：%s", type(e).__name__)
            return self._video_notes_error("读取视频备注失败，请稍后重试")

    async def _api_video_notes_resolve(self):
        from quart import request, jsonify

        _vn, store = self._video_notes_ready()
        if _vn is None or store is None:
            return self._video_notes_error("视频备注功能不可用")
        try:
            body = await request.get_json(silent=True)
            if not isinstance(body, dict):
                return self._video_notes_error("请求内容格式不正确")
            parsed = _vn.parse_video_input(body.get("input"))
            kind = str(parsed.get("kind") or "")
            video_id = str(parsed.get("video_id") or "")
            if kind == "short":
                video_id = str(
                    await self._video_note_resolve_short(str(parsed.get("url") or "")) or ""
                )
                if not video_id:
                    return self._video_notes_error(
                        "短链接解析失败，请稍后重试，或换用完整作品链接/作品编号"
                    )
            if not video_id:
                return self._video_notes_error("没认出抖音作品链接或作品编号")
            entry = store.get_note(video_id)
            return jsonify(
                {
                    "status": "success",
                    "video_id": video_id,
                    "exists": bool(entry),
                    "note": entry,
                }
            )
        except _vn.VideoNoteError as e:
            return self._video_notes_error(str(e))
        except Exception as e:
            logger.warning("[douyin] 解析视频备注作品失败：%s", type(e).__name__)
            return self._video_notes_error("解析作品失败，请稍后重试")

    async def _api_video_notes_save(self):
        from quart import request, jsonify

        _vn, store = self._video_notes_ready()
        if _vn is None or store is None:
            return self._video_notes_error("视频备注功能不可用")
        try:
            body = await request.get_json(silent=True)
            if not isinstance(body, dict):
                return self._video_notes_error("请求内容格式不正确")
            # 先落盘备注；标题/作者只是随后尽力补全，失败不影响保存结果。
            entry = store.save_note(body.get("video_id"), body.get("note"))
        except _vn.VideoNoteError as e:
            return self._video_notes_error(str(e))
        except Exception as e:
            logger.warning("[douyin] 保存视频备注失败：%s", type(e).__name__)
            return self._video_notes_error("保存视频备注失败，请稍后重试")
        video_id = str(entry.get("video_id") or "")
        title, author = "", ""
        try:
            title, author = await self._video_note_fetch_meta(video_id)
        except Exception as e:
            logger.info("[douyin] 补全视频备注标题作者失败：%s", type(e).__name__)
        if title or author:
            try:
                entry = store.update_meta(video_id, title, author) or entry
            except Exception as e:
                logger.warning("[douyin] 更新视频备注标题作者失败：%s", type(e).__name__)
        return jsonify({"status": "success", "note": entry})

    async def _api_video_notes_delete(self):
        from quart import request, jsonify

        _vn, store = self._video_notes_ready()
        if _vn is None or store is None:
            return self._video_notes_error("视频备注功能不可用")
        try:
            body = await request.get_json(silent=True)
            if not isinstance(body, dict):
                return self._video_notes_error("请求内容格式不正确")
            deleted = bool(store.delete_note(body.get("video_id")))
            return jsonify({"status": "success", "deleted": deleted})
        except _vn.VideoNoteError as e:
            return self._video_notes_error(str(e))
        except Exception as e:
            logger.warning("[douyin] 删除视频备注失败：%s", type(e).__name__)
            return self._video_notes_error("删除视频备注失败，请稍后重试")

    # ---------------- 发言记录接口（本地补丁 comment_history_20270102） ----------------

    async def _api_comment_history_list(self):
        from quart import jsonify

        _ch = globals().get("_CH_MODULE")
        store = getattr(self, "_comment_history_store", None)
        if _ch is None or store is None:
            return jsonify({"status": "error", "message": "发言记录功能不可用"})
        try:
            return jsonify({"status": "success", "records": store.list_records()})
        except Exception as e:
            logger.warning("[douyin] 读取发言记录失败：%s", type(e).__name__)
            return jsonify({"status": "error", "message": "读取发言记录失败，请稍后重试"})

    async def _api_comment_history_delete(self):
        from quart import request, jsonify

        _ch = globals().get("_CH_MODULE")
        store = getattr(self, "_comment_history_store", None)
        if _ch is None or store is None:
            return jsonify({"status": "error", "message": "发言记录功能不可用"})
        try:
            body = await request.get_json(silent=True)
            if not isinstance(body, dict):
                return jsonify({"status": "error", "message": "请求内容格式不正确"})
            deleted = bool(store.delete_record(body.get("id")))
            return jsonify({"status": "success", "deleted": deleted})
        except Exception as e:
            err_cls = getattr(_ch, "CommentHistoryError", None)
            if err_cls is not None and isinstance(e, err_cls):
                return jsonify({"status": "error", "message": str(e)})
            logger.warning("[douyin] 删除发言记录失败：%s", type(e).__name__)
            return jsonify({"status": "error", "message": "删除发言记录失败，请稍后重试"})

    def _record_comment_history(
        self,
        kind,
        video_title,
        text,
        video_id="",
        target_name="",
        target_text="",
        mention_name="",
        ts=None,
    ) -> bool:
        """记录一条实际发送成功的发言；任何失败只警告类型，不影响发送结果或回复状态。"""
        _ch = globals().get("_CH_MODULE")
        store = getattr(self, "_comment_history_store", None)
        if _ch is None or store is None:
            return False
        try:
            store.record(
                kind,
                video_title,
                text,
                video_id=video_id,
                target_name=target_name,
                target_text=target_text,
                mention_name=mention_name,
                now=ts,
            )
            return True
        except Exception as e:
            logger.warning("[douyin] 记录发言历史失败：%s", type(e).__name__)
            return False

    # 本地补丁(comment_history_query_20270102)：聊天查询的发言正文排版，与面板 formatHistoryMessage 一致。
    @staticmethod
    def _format_comment_history_record(record) -> str:
        """只读排版一条发言：保留完整正文，仅按面板规则补空值占位。"""

        def text_of(value):
            return "" if value is None else str(value)

        raw_text = text_of(record.get("text"))
        kind = record.get("kind")
        if kind == "reply":
            target_name = text_of(record.get("target_name"))
            if not target_name.strip():
                target_name = "对方"
            target_text = text_of(record.get("target_text"))
            if not target_text.strip():
                target_text = "（没取到原评论）"
            return "回复 @" + target_name + "：" + target_text + "\n我：" + raw_text
        if kind == "mention":
            mention_name = text_of(record.get("mention_name"))
            if not mention_name.strip():
                mention_name = "主人"
            if not raw_text.strip():
                return "@" + mention_name
            return "@" + mention_name + " " + raw_text
        return raw_text

    async def _video_note_resolve_short(self, url):
        """单次跟随短链跳转取作品编号；不弹页面、不抢浏览任务，失败回退桥接解析。"""
        import asyncio

        _vn = globals().get("_VN_MODULE")
        if _vn is None:
            return ""
        raw_url = str(url or "").strip()
        if not raw_url:
            return ""
        video_id = ""
        # 优先用插件自带的解析器（只做 HTTP 跳转），总超时约 10 秒。
        try:
            here = os.path.dirname(os.path.abspath(__file__))
            if here not in sys.path:
                sys.path.append(here)
            from dycore.douyin import DouyinExtractor

            async def _follow():
                ex = DouyinExtractor(timeout=8)
                return await ex.resolve_short_url(raw_url)

            try:
                final_url = await asyncio.wait_for(_follow(), timeout=10.0)
                video_id = str(_vn.extract_id_from_url(str(final_url or "")) or "")
            except asyncio.TimeoutError:
                logger.info("[douyin] 视频备注短链接解析超时")
                video_id = ""
            except Exception as e:
                logger.info("[douyin] 视频备注短链接解析失败：%s", type(e).__name__)
                video_id = ""
        except Exception as e:
            logger.info("[douyin] 视频备注短链接解析器不可用：%s", type(e).__name__)
            video_id = ""
        if video_id:
            return video_id
        # 自带解析器拿不到时，回退现有桥接接口，仍只取一次。
        try:
            path = "/resolve_link?url=" + urllib.parse.quote(raw_url, safe="")
            data = await self._bridge_get(path, timeout=15)
            if isinstance(data, dict):
                mid = str(data.get("modal_id") or "").strip()
                if mid.isdigit() and 15 <= len(mid) <= 25:
                    return mid
                got = str(_vn.extract_id_from_url(str(data.get("url") or "")) or "")
                if got.isdigit() and 15 <= len(got) <= 25:
                    return got
        except Exception as e:
            logger.info("[douyin] 视频备注短链接桥接解析失败：%s", type(e).__name__)
        return ""

    async def _video_note_fetch_meta(self, video_id):
        """尽力补全备注的标题/作者；任何失败只记简短类型并返回空，不抛给保存接口。"""
        import asyncio

        vid = str(video_id or "").strip()
        if not (vid.isdigit() and 15 <= len(vid) <= 25):
            return "", ""
        try:
            here = os.path.dirname(os.path.abspath(__file__))
            if here not in sys.path:
                sys.path.append(here)
            from dycore.douyin import DouyinExtractor

            async def _parse():
                ex = DouyinExtractor(timeout=4.0)
                return await ex.parse("https://www.douyin.com/video/" + vid)

            try:
                result = await asyncio.wait_for(_parse(), timeout=5.0)
            except asyncio.TimeoutError:
                logger.info("[douyin] 补全视频备注标题作者超时")
                return "", ""
            except Exception as e:
                logger.info("[douyin] 补全视频备注标题作者失败：%s", type(e).__name__)
                return "", ""
            if not result:
                logger.info("[douyin] 补全视频备注标题作者为空")
                return "", ""
            title = str(getattr(result, "title", None) or "").strip()
            author = str(getattr(result, "author", None) or "").strip()
            return title, author
        except Exception as e:
            logger.info("[douyin] 补全视频备注标题作者失败：%s", type(e).__name__)
            return "", ""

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

    def _make_platform_entry(self, platforms):
        """本地补丁(platformauto_20270102)：按适配器默认模板生成一份新的平台配置。"""
        used = {str(x.get("id") or "") for x in platforms if isinstance(x, dict)}
        pid = "douyin"
        n = 2
        while pid in used:
            pid = "douyin_%d" % n
            n += 1
        entry = {}
        tmpl = getattr(_ADAPTER_MODULE, "DEFAULT_CONFIG", None)
        if isinstance(tmpl, dict):
            entry.update(tmpl)
        entry.update({"id": pid, "type": "douyin", "enable": True})
        return entry

    async def _ensure_platform(self) -> bool:
        """确保抖音私信平台已接入；没有配置时自动新增并启用（不改已有条目）。

        本地补丁(platformauto_20270102)：适配器只注册类型，新装不会自动有实例。
        只在 AstrBot 配置对象上追加标准默认条目并保存，再交给核心加载；已有
        同类型条目（包括用户主动禁用的）保持原样，已加载的实例不重复创建。
        """
        pm = getattr(self.context, "platform_manager", None)
        if pm is None:
            return False
        for inst in getattr(pm, "platform_insts", []):
            try:
                if inst.meta().name == "douyin":
                    return True
            except Exception:
                continue
        if _ADAPTER_MODULE is None:
            logger.warning("[douyin] 平台适配器未加载，无法自动接入抖音私信")
            return False
        cfg = getattr(pm, "astrbot_config", None)
        platforms = cfg.get("platform") if isinstance(cfg, dict) else None
        if not isinstance(platforms, list):
            logger.warning("[douyin] 读不到 AstrBot 平台配置列表，无法自动接入抖音私信")
            return False
        entries = [
            x for x in platforms if isinstance(x, dict) and x.get("type") == "douyin"
        ]
        entry = next((x for x in entries if x.get("enable")), entries[0] if entries else None)
        created = False
        if entry is None:
            entry = self._make_platform_entry(platforms)
            platforms.append(entry)
            try:
                save = getattr(cfg, "save_config", None)
                if not callable(save):
                    raise RuntimeError("配置对象不支持保存")
                save()
            except Exception as e:
                try:
                    platforms.remove(entry)
                except Exception:
                    pass
                logger.warning("[douyin] 自动新增抖音私信平台配置失败：%s", e)
                return False
            created = True
            logger.info("[douyin] 已自动新增抖音私信平台配置（id=%s）", entry.get("id"))
        elif not entry.get("enable"):
            logger.info("[douyin] 抖音私信平台配置已存在但被禁用，不自动启用")
            return False
        try:
            await pm.load_platform(entry)
        except Exception as e:
            logger.warning("[douyin] 加载抖音私信平台失败：%s", e)
            return False
        found = None
        for inst in getattr(pm, "platform_insts", []):
            try:
                if inst.meta().name == "douyin":
                    found = inst
                    break
            except Exception:
                continue
        if found is None:
            logger.warning("[douyin] 抖音平台配置已存在，但实例没有启动；请检查适配器注册和平台配置")
            return False
        try:
            if not getattr(found, "_birth", None):
                found._birth = "auto_created" if created else "backfill"
        except Exception:
            pass
        logger.info(
            "[douyin] 平台实例已启动（id=%s，来源=%s）",
            entry.get("id"),
            "auto_created" if created else "backfill",
        )
        return True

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
                c = getattr(self, "_comment_task", None)
                if c is None or c.done():
                    self._comment_task = asyncio.create_task(self._comment_notice_loop())
            except Exception as e:
                logger.warning("[douyin] 守护任务出错：%s", e)
            # 内置桥守护：/health 探测失败且过了冷却才考虑拉起 bridgepkg 版。
            # 只有 refused（端口没人/10061 拒绝）才拉，超时等 down 不拉；
            # down 只记一条 warning，ok 不做事。(A-23 refused_only)
            # 本地补丁(bridge_proto_20270102)：只有明确 incompatible（/health 缺协议版本
            # 或版本过旧）才进入受控恢复；refused/down/ok 的原逻辑保持不变。
            try:
                now = time.time()
                autostart = self.cfg_bool("bridge_autostart")
                if autostart and now - getattr(self, "_bridge_spawn_ts", 0) > 120:
                    kind = await self._bridge_fail_kind()
                    if kind == "refused":
                        self._bridge_spawn_ts = now
                        logger.warning("[douyin] 桥端口无服务，拉起内置桥…")
                        await self._spawn_bundled_bridge()
                    elif kind == "incompatible":
                        # 先记冷却再尝试：终止失败/端口仍在/拉起失败都不会每轮重复杀。
                        self._bridge_spawn_ts = now
                        ok = await self._recover_incompatible_bridge()
                        if not ok:
                            logger.warning(
                                "[douyin] 旧桥接口不兼容且未能自动替换；请手动重启桥到新版（120 秒内不再重试）"
                            )
                    elif kind != "ok":
                        logger.warning("[douyin] 桥探测失败（%s），不拉起内置桥", kind)
                elif not autostart and now - getattr(self, "_bridge_proto_notice_ts", 0) > 120:
                    # 关闭自动拉起：只探测并提示旧桥不兼容，绝不拉起或结束任何进程。
                    self._bridge_proto_notice_ts = now
                    kind = await self._bridge_fail_kind()
                    if kind == "incompatible":
                        logger.warning(
                            "[douyin] 桥接口不兼容（旧桥缺整轮占用牌接口，私信、评论、看视频不可用），"
                            "但 bridge_autostart 已关闭；不会结束或拉起任何进程，请手动重启桥到新版"
                        )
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
        名单校验并给 douyin_user_id（面板④ 你的抖音号）——填了它就是填了转发给谁。"""
        limit = self.cfg_int("daily_max_shares")
        if limit <= 0 and not manual:
            return False, "每天最多分享几条=0，主动分享已关闭"

        ledger = self.load_ledger()
        if ledger["share"]["count"] >= limit and not manual:
            return False, f"今日已分享 {ledger['share']['count']}/{limit} 条，达上限"

        if not str(self.cfg("douyin_user_id") or "").strip():
            return False, "没有设置你的抖音号（面板④ 平台｜你的抖音号）"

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
            hint = await self._bridge_problem_text(timeout=3)
            return "桥当前登录态：查询失败。" + (hint or "桥连不上、忙或异常")
        # 本地补丁(bridge_proto_20270102)：旧桥即使回 logged_in=true，也不能只说“已登录”，
        # 必须明确提示接口不兼容与处理方向；兼容的新桥保持原文案。
        if isinstance(data, dict) and data.get("ok") is True and not _bridge_health_compatible(data):
            if data.get("logged_in") is True:
                state = "已登录"
            elif data.get("logged_in") is False:
                state = "未登录"
            else:
                state = "登录态未知"
            return (
                f"桥当前登录态：{state}；但桥版本过旧/接口不兼容，私信、评论、看视频暂不可用。"
                "新版会自动核对并替换由本插件拉起的旧桥；若已关闭自动拉起、或使用外部/自定义桥，"
                "请手动重启桥到新版。"
            )
        if isinstance(data, dict) and data.get("ok") is True:
            if data.get("logged_in") is True:
                return "桥当前登录态：已登录"
            if data.get("logged_in") is False:
                return "桥当前登录态：未登录"
        hint = await self._bridge_problem_text(timeout=3)
        return "桥当前登录态：查询失败。" + (hint or "桥连不上、忙或异常")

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
            hint = await self._bridge_problem_text()
            lines.append(f"读取失败：{e}" + (f"\n{hint}" if hint else ""))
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
            hint = await self._bridge_problem_text()
            yield event.plain_result(f"刷失败了：{e}" + (f"\n{hint}" if hint else ""))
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

    @filter.permission_type(PermissionType.ADMIN)
    @filter.command("抖音发言查询")
    async def cmd_comment_history_query(self, event: AstrMessageEvent):
        """管理员只读查询最近抖音发言，在原会话回一条纯文字汇总（最多 10 条）。"""
        # 本地补丁(comment_history_query_20270102)：不写入、不外发；失败只记异常类型。
        try:
            store = getattr(self, "_comment_history_store", None)
            list_records = getattr(store, "list_records", None)
            if not callable(list_records):
                raise TypeError("comment history store unavailable")
            shown = list_records()[:10]
            if not shown:
                reply = "还没有抖音发言记录。"
            else:
                lines = [f"最近 {len(shown)} 条抖音发言（最新在前）："]
                for idx, record in enumerate(shown, start=1):
                    raw_title = record.get("video_title")
                    raw_title = "" if raw_title is None else str(raw_title)
                    title = f"《{raw_title}》" if raw_title.strip() else "（没取到视频标题）"
                    sent_at = datetime.fromtimestamp(record.get("ts")).strftime("%Y-%m-%d %H:%M:%S")
                    message = self._format_comment_history_record(record)
                    lines.append(f"{idx}. {sent_at}｜{title}\n{message}")
                reply = "\n\n".join(lines)
        except Exception as e:
            logger.warning("[douyin] 查询发言记录失败：%s", type(e).__name__)
            reply = "读取抖音发言记录失败，请稍后再试。"
        yield event.plain_result(reply)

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
        """探测桥：ok / refused(端口没人=10061，死透) / down(超时等，可能假死) / incompatible(接口不兼容)。

        本地补丁(bridge_proto_20270102)：HTTP 200 不再直接当 ok；/health 必须是 JSON 对象，
        且 ok=True、api_version 为 >= 要求的不带 bool 整数。缺版本/旧版本/坏 JSON 归为
        incompatible；断连、超时、拒绝等网络异常的 refused/down 判定保持原样。
        """
        import anyio
        import urllib.error
        import urllib.request

        def call():
            with urllib.request.urlopen(self._bridge_url() + "/health", timeout=3) as r:
                raw = r.read()
            try:
                import json as _json

                data = _json.loads(raw.decode("utf-8"))
            except Exception:
                return "incompatible"
            return "ok" if _bridge_health_compatible(data) else "incompatible"

        try:
            return await anyio.to_thread.run_sync(call)
        except urllib.error.URLError as e:
            reason = getattr(e, "reason", None)
            if isinstance(reason, ConnectionRefusedError) or "10061" in str(reason):
                return "refused"
            return "down"
        except Exception:
            return "down"

    # 本地补丁(bridgediag_20270102)：只在桥不可用时做三项精简诊断，不新增后台任务或配置。
    def _bridge_recent_error(self) -> tuple[str, str]:
        """从本次启动后更新过的 spawn.log / service.log 里取最后一条含错误关键字的原文。"""
        base = self._bridge_workdir()
        logs = [
            os.path.join(base, "logs", "spawn.log"),
            os.path.join(base, "logs", "service.log"),
        ]
        last_launch = float(getattr(self, "_bridge_last_launch_at", 0.0) or 0.0)
        choices = []
        for path in logs:
            try:
                st = os.stat(path)
                # 新拉起后的日志才用于本次诊断，避免把很久以前的旧报错当现在的原因。
                if last_launch and st.st_mtime + 1.0 < last_launch:
                    continue
                with open(path, "rb") as f:
                    try:
                        f.seek(max(0, st.st_size - 8192))
                    except Exception:
                        pass
                    text = f.read().decode("utf-8", errors="replace")
                choices.append((st.st_mtime, path, text))
            except Exception:
                continue
        choices.sort(key=lambda x: x[0], reverse=True)
        keys = (
            "traceback", "exception", "error", "failed", "失败", "错误",
            "denied", "拒绝访问", "no such", "not found", "cannot", "无法",
            "timed out", "timeout", "超时", "占用", "already in use",
        )
        for _mtime, path, text in choices:
            for line in reversed(text.splitlines()):
                line = line.strip()
                if not line:
                    continue
                low = line.lower()
                if any(k in low for k in keys):
                    return line[:240], path
        return "", logs[0]

    async def _bridge_problem_text(self, timeout: int = 3) -> str:
        """把桥不可用的真实原因说清：他程序占端口 / 浏览器安装状态 / 启动报错。"""
        try:
            kind = await self._bridge_fail_kind()
        except Exception:
            kind = "down"
        if kind == "ok":
            return ""
        port = self._bridge_port()
        base = self._bridge_workdir()
        logs_dir = os.path.join(base, "logs")
        if kind == "incompatible":
            try:
                data = await self._bridge_get("/health", timeout=timeout)
            except Exception:
                data = None
            own_shape = isinstance(data, dict) and (
                data.get("service") == "douyin-bridge"
                or "logged_in" in data
            )
            if own_shape:
                return (
                    "检测到旧版或不兼容的抖音桥。新版会在后台自动替换由本插件拉起的旧桥；"
                    "如果仍未恢复，请手动重启桥。"
                )
            return (
                f"端口 {port} 上有别的程序在回应，不是本插件的抖音桥。"
                "请关掉占用该端口的程序，或给桥换一个端口。"
            )
        if kind == "refused":
            marker = os.path.join(base, ".pw_ok")
            if not os.path.isfile(marker):
                task = getattr(self, "_pw_install_task", None)
                if getattr(self, "_pw_install_state", "idle") == "running" or (
                    task is not None and not task.done()
                ):
                    return "桥还没起来：浏览器正在首次安装，装好后会自动启动，请稍等。"
                if getattr(self, "_pw_install_state", "idle") == "failed":
                    why = str(getattr(self, "_pw_install_error", "") or "未知错误")
                    return f"桥还没起来：浏览器安装失败（{why}），后台稍后会自动重试。"
                return "桥还没起来：浏览器还没装好，后台会开始安装，可能要几分钟，请稍等。"
            launch_error = str(getattr(self, "_bridge_last_launch_error", "") or "").strip()
            if launch_error:
                return (
                    f"桥没有运行：启动程序失败（{launch_error}）。"
                    f"\n完整日志：{os.path.join(logs_dir, 'spawn.log')}"
                )
            excerpt, path = self._bridge_recent_error()
            if excerpt:
                return f"桥没有运行。最近一次启动报错：{excerpt}\n完整日志：{path}"
            return (
                "桥没有运行，可能还没启动完或启动后很快退出。"
                f"可查看日志：{os.path.join(logs_dir, 'spawn.log')}"
            )
        excerpt, path = self._bridge_recent_error()
        if excerpt:
            return f"桥端口有回应但不正常（超时或异常），不是“还在下载浏览器”。最近错误：{excerpt}\n完整日志：{path}"
        return (
            "桥端口有回应但不正常（超时或异常），不是“还在下载浏览器”。"
            f"可稍后重试并查看：{os.path.join(logs_dir, 'spawn.log')}"
        )

    # ---------------- 本地补丁(bridge_proto_20270102)：安全替换自有旧桥 ----------------

    def _bridge_netstat_text(self) -> str:
        """读取本机 TCP 监听列表（Windows netstat -ano）；失败返回空串，调用方据此放弃。"""
        import subprocess

        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            r = subprocess.run(
                ["netstat", "-ano"],
                capture_output=True,
                timeout=10,
                creationflags=flags,
            )
        except Exception:
            return ""
        if getattr(r, "returncode", None) != 0:
            return ""
        raw = getattr(r, "stdout", b"") or b""
        if isinstance(raw, (bytes, bytearray)):
            return bytes(raw).decode("utf-8", errors="replace")
        return str(raw)

    def _bridge_process_cmdline(self, pid: int) -> str:
        """用 PowerShell/CIM 读指定 PID 的命令行；PowerShell 输出 UTF-8 的 Base64，避开中文路径编码坑。

        读不到/超时/返回非零一律返回空串；调用方不得在没有命令行的情况下结束进程。
        """
        import base64
        import subprocess

        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return ""
        ps = (
            "$s=(Get-CimInstance Win32_Process -Filter 'ProcessId=%d').CommandLine;"
            "if ($null -ne $s -and $s -ne '') {"
            "[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($s)) }" % pid
        )
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            r = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
                capture_output=True,
                timeout=10,
                creationflags=flags,
            )
        except Exception:
            return ""
        if getattr(r, "returncode", None) != 0:
            return ""
        raw = getattr(r, "stdout", b"") or b""
        try:
            b64 = bytes(raw).decode("ascii", errors="ignore").strip()
            if not b64:
                return ""
            return base64.b64decode(b64).decode("utf-8", errors="replace").strip()
        except Exception:
            return ""

    def _bridge_kill_tree(self, pid: int) -> bool:
        """受控结束已确认的单个旧桥进程树（taskkill /PID <pid> /T /F），不按进程名泛杀。"""
        import subprocess

        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return False
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            r = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=15,
                creationflags=flags,
            )
        except Exception as e:
            logger.warning("[douyin] 结束旧桥进程失败（PID=%s）：%s", pid, type(e).__name__)
            return False
        if getattr(r, "returncode", None) != 0:
            raw = getattr(r, "stderr", b"") or getattr(r, "stdout", b"") or b""
            try:
                text = bytes(raw).decode("utf-8", errors="replace").strip() if isinstance(raw, (bytes, bytearray)) else str(raw).strip()
            except Exception:
                text = ""
            logger.warning(
                "[douyin] taskkill 未成功（PID=%s，退出码 %s）：%s",
                pid,
                getattr(r, "returncode", None),
                text[:200],
            )
            return False
        return True

    async def _wait_bridge_port_gone(self) -> bool:
        """等待原端口不再响应（只接受 refused）；超时仍 down/incompatible/ok 都算未释放。"""
        import asyncio

        attempts = max(1, int(_BRIDGE_RECOVER_WAIT_ATTEMPTS))
        for i in range(attempts):
            try:
                kind = await self._bridge_fail_kind()
            except Exception:
                kind = "down"
            if kind == "refused":
                return True
            if i + 1 < attempts:
                await asyncio.sleep(_BRIDGE_RECOVER_WAIT_SECONDS)
        return False

    async def _recover_incompatible_bridge(self) -> bool:
        """安全替换接口不兼容的旧桥：仅 Windows、仅本插件 _HERE/bridgepkg/service.py 的进程。

        任何不确定（netstat/命令行读取失败、PID 不唯一、非 Python、别的脚本/外部桥、PID 0、
        当前主进程）都不结束进程，只记 warning 让用户手动重启/升级桥。
        调用方需先确认 bridge_autostart 开启且响应确实不兼容，并设置冷却。
        """
        from urllib.parse import urlparse

        if sys.platform != "win32":
            logger.warning(
                "[douyin] 桥接口不兼容：当前平台不支持自动重启旧桥，未结束任何进程；请手动重启桥到新版"
            )
            return False
        port = self._bridge_port()
        host = urlparse(self._bridge_url()).hostname or "127.0.0.1"
        try:
            text = self._bridge_netstat_text()
        except Exception:
            text = ""
        if not text:
            logger.warning(
                "[douyin] 桥接口不兼容，但读不到监听列表（netstat 失败）；未结束任何进程，请手动重启桥到新版"
            )
            return False
        pids = _parse_listening_pids(text, port, host)
        if len(pids) != 1:
            logger.warning(
                "[douyin] 桥接口不兼容，但端口 %s 上找到 %s 个监听 PID（%s）；无法确认唯一旧桥，"
                "未结束任何进程，请手动重启桥到新版",
                port,
                len(pids),
                pids,
            )
            return False
        pid = pids[0]
        if pid == os.getpid():
            logger.warning(
                "[douyin] 桥接口不兼容，但监听 PID=%s 是当前主程序自身；未结束任何进程，请手动检查桥",
                pid,
            )
            return False
        try:
            cmd = self._bridge_process_cmdline(pid)
        except Exception:
            cmd = ""
        if not cmd:
            logger.warning(
                "[douyin] 桥接口不兼容，但读不到监听进程 PID=%s 的命令行；无法确认归属，"
                "未结束任何进程，请手动重启桥到新版",
                pid,
            )
            return False
        expected = os.path.join(_HERE, "bridgepkg", "service.py")
        if not _bridge_cmdline_matches(cmd, expected):
            logger.warning(
                "[douyin] 桥接口不兼容，但 PID=%s 不是本插件的 bridgepkg/service.py"
                "（可能是外部/自定义桥或其他程序）；未结束任何进程，请手动重启或升级桥",
                pid,
            )
            return False
        logger.warning(
            "[douyin] 旧桥接口不兼容（缺整轮占用牌接口，api_version<%s）：确认 PID=%s 是本插件拉起的旧桥，"
            "结束其进程树并重启新版…",
            _BRIDGE_API_VERSION,
            pid,
        )
        try:
            killed = self._bridge_kill_tree(pid)
        except Exception:
            killed = False
        if not killed:
            logger.warning(
                "[douyin] 旧桥 PID=%s 结束失败（或未确认成功）；不再重复结束进程，也不拉起新桥；请手动重启/升级桥",
                pid,
            )
            return False
        if not await self._wait_bridge_port_gone():
            logger.warning(
                "[douyin] 已结束旧桥 PID=%s，但端口 %s 仍被占用或无响应；不拉起新桥（避免撞端口），请手动检查后重启/升级桥",
                pid,
                port,
            )
            return False
        logger.info("[douyin] 旧桥 PID=%s 已结束，端口 %s 已释放；拉起新版内置桥…", pid, port)
        try:
            await self._spawn_bundled_bridge()
        except Exception as e:
            logger.warning(
                "[douyin] 旧桥 PID=%s 已结束，但拉起新版内置桥失败：%s；请手动重启/升级桥",
                pid,
                type(e).__name__,
            )
            return False
        logger.info("[douyin] 旧桥 PID=%s 已清理并已请求拉起新版内置桥", pid)
        return True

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
            self._pw_install_state = "running"
            self._pw_install_error = ""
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

        self._bridge_last_launch_at = time.time()
        self._bridge_last_launch_error = ""
        try:
            await anyio.to_thread.run_sync(_spawn)
        except Exception as e:
            self._bridge_last_launch_error = f"{type(e).__name__}: {str(e)[:160]}"
            raise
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
        self._pw_install_state = "running"
        self._pw_install_error = ""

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
            self._pw_install_state = "failed"
            self._pw_install_error = f"安装超时（{getattr(e, 'timeout', None)} 秒）"
            logger.warning(
                "%s超时（timeout=%s 秒），stderr 尾部：%s",
                label,
                getattr(e, "timeout", None),
                _tail(getattr(e, "stderr", None)),
            )
            return False
        except Exception as e:
            self._pw_install_state = "failed"
            self._pw_install_error = f"{type(e).__name__}: {str(e)[:120]}"
            logger.warning("%s异常：%r", label, e)
            return False

        rc = getattr(res, "returncode", None)
        if rc != 0:
            tail = _tail(getattr(res, "stderr", None)).strip()
            last_line = next((ln.strip() for ln in reversed(tail.splitlines()) if ln.strip()), "")
            self._pw_install_state = "failed"
            self._pw_install_error = f"退出码 {rc}" + (f"：{last_line[:160]}" if last_line else "")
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
            self._pw_install_state = "failed"
            self._pw_install_error = f"写安装标记失败：{type(e).__name__}"
            logger.warning("%s成功但写标记失败（%s）：%r", label, marker, e)
            return False
        self._pw_install_state = "ok"
        self._pw_install_error = ""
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

    # 本地补丁(dm_target_20270102)：主动发私信与自动回复共用唯一收件人配置，停用独立名单。
    @filter.llm_tool(name="douyin_dm_send")
    async def tool_dm_send(self, event: AstrMessageEvent, text: str, name: str = ""):
        """给面板配置的唯一抖音联系人发一条私信。

        收件人固定取转发对象昵称和你的抖音号，不使用调用方提供的名字。

        Args:
            text(string): 要发送的内容
            name(string): 旧调用保留的可选参数，传了也忽略
        """
        if not self.cfg_bool("dm_reply_enabled"):
            return "私信自动回复已关闭，没发。"
        target = str(self.cfg("share_target_name") or "").strip()
        uid = str(self.cfg("douyin_user_id") or "").strip()
        if not target or not uid:
            return "私信目标没配完整：需要同时填写「转发对象的昵称」和「你的抖音号」，没发。"
        try:
            data = await self._bridge_post("/dm/send", {"name": target, "text": text})
        except Exception as e:
            return f"发送失败：{e}"
        return "发出去了。" if data.get("ok") else "发送没成功，检查一下登录态。"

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
            hint = await self._bridge_problem_text()
            return f"看视频失败：{e}" + (f"\n{hint}" if hint else "")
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
            hint = await self._bridge_problem_text()
            return f"看链接失败：{type(e).__name__}: {e}" + (f"\n{hint}" if hint else "")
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
            return "没有设置你的抖音号（面板④ 平台｜你的抖音号）。"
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
        if data.get("ok"):
            # 本地补丁(comment_history_20270102)：普通评论明确发送成功后才记一条发言。
            try:
                _hist_raw_title = str(getattr(self, "_material_title", "") or "")
                _hist_title = ""
                try:
                    _clean_title_fn = getattr(self, "_clean_title", None)
                    if callable(_clean_title_fn):
                        _hist_title = str(_clean_title_fn(_hist_raw_title) or "")
                except Exception:
                    _hist_title = ""
                if not _hist_title:
                    _hist_title = str(getattr(self, "_material_title", "") or title or "")
                _record_hist = getattr(self, "_record_comment_history", None)
                if callable(_record_hist):
                    _record_hist("comment", _hist_title, text.strip(), video_id=mid)
            except Exception as _e_hist:
                logger.warning("[douyin] 记录自主评论发言失败：%s", type(_e_hist).__name__)
        return f"已评论：「{text.strip()[:80]}」" if data.get("ok") else f"发评论失败：{data.get('error')}"

    @filter.llm_tool(name="douyin_share")
    async def tool_share(self, event: AstrMessageEvent, title: str):
        """把刷到的视频用抖音原生转发功能分享给别人（默认转发名单里的第一个）。

        Args:
            title(string): 视频标题，用最近一轮自主刷材料里的那个标题
        """
        if not str(self.cfg("douyin_user_id") or "").strip():
            return "没有设置你的抖音号（面板④ 平台｜你的抖音号）。"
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
            hint = await self._bridge_problem_text(timeout=5)
            yield event.plain_result(hint or "桥暂时连不上，请稍后再发「抖音扫码登录」。")
            return
        if not isinstance(h, dict):
            h = {}
        if h.get("logged_in"):
            yield event.plain_result("桥已有登录态，不用重新扫码。")
            return
        if not h.get("ok"):
            hint = await self._bridge_problem_text(timeout=5)
            yield event.plain_result(hint or "桥还没准备好，等一会儿再发「抖音扫码登录」。")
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
                    "当前桥是无窗口模式，扫码窗口打不开。首次扫码要在有桌面的电脑上；"
                    "若在服务器或容器里，请改到本机登录，或在配置里把 bridge_headless 关掉后重启桥再试。"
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
            "请在 10 分钟内用手机抖音扫码确认；扫码成功后窗口会保留，请不要关；"
            "完成后发「抖音状态」看登录结果。\n"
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
        else:
            _asr_note = str(raw.get("asr_note") or "").strip()
            if _asr_note:
                lines.append("音频没转写：" + _asr_note)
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
        if getattr(self, "_comment_task", None) is None:
            self._comment_task = asyncio.create_task(self._comment_notice_loop())
            logger.info("[douyin] 评论区通知监听已启动（%s）",
                        "开" if self.cfg_bool("comment_reply_enabled") else "关")

    # ---------------- 评论区通知监听 ----------------

    def _comment_state_path(self) -> str:
        return os.path.join(self.data_dir, "comment_notice_state.json")

    def _load_comment_state(self):
        import json
        p = self._comment_state_path()
        if not os.path.exists(p):
            return None
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return None
            data.setdefault("seen", {})
            data.setdefault("daily", {"date": _today(), "count": 0})
            return data
        except Exception:
            return None

    def _save_comment_state(self, state: dict) -> None:
        import json
        p = self._comment_state_path()
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, p)

    def _main_umo(self) -> str:
        umo = str(self.cfg("shared_qq_umo") or "").strip()
        if umo:
            return umo
        return "douyin:FriendMessage:%s" % str(self.cfg("douyin_user_id") or "").strip()

    def _comment_notice_type_label(self, n: dict):
        import json
        nt = 0
        try:
            extra = (n.get("general_notice") or {}).get("message_extra") or ""
            nt = int(json.loads(extra).get("notice_type") or 0)
        except Exception:
            pass
        if n.get("at"):
            return "在评论中提到了你", nt
        if n.get("comment"):
            ct = (n.get("comment") or {}).get("comment_type")
            if ct == 2:
                return "回复了你的评论", nt
            return "评论了你的作品", nt
        if n.get("digg"):
            return "赞了你的作品", nt
        if n.get("follow"):
            return "关注了你", nt
        return "未知通知", nt

    def _comment_parse_floor(self, floor_res: dict) -> dict:
        import re

        def sec(href):
            m = re.search(r"/user/(MS4wLjAB[^/?#]+)", str(href or ""))
            return m.group(1) if m else ""

        self_sec = str(floor_res.get("selfSec") or "")
        desc = str(floor_res.get("desc") or "")
        parts = [p.strip() for p in desc.split("|") if p.strip()]
        title = ""
        for p in parts:
            if p.startswith("@") or p.startswith("·") or p.startswith("#") or "作者声明" in p:
                continue
            title = p
            break
        if not title:
            title = desc[:80]
        video_author_name = ""
        if parts and parts[0].startswith("@"):
            video_author_name = parts[0].lstrip("@").strip()
        video_author_sec = sec(floor_res.get("authorHref"))
        parsed = []
        for item in floor_res.get("items") or []:
            lines = [str(s).strip() for s in (item.get("lines") or []) if str(s).strip()]
            links = item.get("links") or []
            author_sec = sec(links[0].get("href")) if links else ""
            author_name = ""
            for l in links:
                lt = str(l.get("text") or "").strip()
                if lt:
                    author_name = lt.lstrip("@").strip()
                    break
            if not author_name:
                author_name = lines[0] if lines else ""
            reply_to_name = ""
            if lines and author_name and lines[0].startswith(author_name):
                extra = lines[0][len(author_name):].strip()
                if extra:
                    reply_to_name = extra
            time_line = ""
            for s in lines:
                if "·" in s and re.search(r"(周|月|天|小时|分钟|刚刚|昨天|前天)", s):
                    time_line = s
                    break
            idx = lines.index(time_line) if time_line in lines else -1
            body_lines = []
            if idx > 0:
                for s in lines[1:idx]:
                    if s in ("...", "作者", "展开", "收起", "互相关注", "朋友", "粉丝", "关注"):
                        continue
                    if s == author_name:
                        continue
                    if re.match(r"^(作者赞过|作者置顶|置顶|展开\s*\d+\s*条回复|收起.*回复)$", s):
                        continue
                    body_lines.append(s)
            # 本地补丁(comment_multiline_20270102)：多行正文按原顺序全部保留，不再只取最长一行。
            body = "\n".join(body_lines).strip() if body_lines else ""
            if not body:
                body = "[表情]"
            parent_index = int(item.get("parentIndex", -1))
            reply_to_sec = ""
            if reply_to_name:
                for l in links:
                    lt = str(l.get("text") or "").strip()
                    if lt and (lt == reply_to_name or reply_to_name in lt):
                        reply_to_sec = sec(l.get("href"))
                        break
                if not reply_to_sec and len(links) > 1:
                    reply_to_sec = sec(links[1].get("href"))
            if not reply_to_sec and parent_index >= 0 and parent_index < len(parsed):
                reply_to_sec = parsed[parent_index].get("author_sec") or ""
                if not reply_to_name:
                    reply_to_name = parsed[parent_index].get("author_name") or ""
            parsed.append({
                "index": len(parsed) + 1,
                "parent_index": parent_index,
                "author_sec": author_sec,
                "author_name": author_name,
                "reply_to_sec": reply_to_sec,
                "reply_to_name": reply_to_name,
                "text": body,
                "time": time_line,
                "likes": str(item.get("likes") or ""),
                "is_bot": bool(author_sec and self_sec and author_sec == self_sec),
            })
        target = parsed[-1] if parsed else {}
        return {
            "title": title,
            "video_author_sec": video_author_sec,
            "video_author_name": video_author_name,
            # 本地补丁(comment_gate_tree_20270102)：仅供判断上下文按抖音 ID 识别 bot 自己，不持久化。
            "self_sec": self_sec,
            "is_own_video": bool(video_author_sec and self_sec and video_author_sec == self_sec),
            "messages": parsed,
            "target": target,
        }

    # 本地补丁(owneriso_20261231)：评论区区分直属用户和路人。
    def _comment_owner_sec(self) -> str:
        return str(self.cfg("comment_owner_sec_uid") or "").strip()

    def _comment_target_is_owner(self, floor_data: dict) -> bool:
        """楼层最下面那条（这次要回的）的作者是不是直属用户。"""
        owner = self._comment_owner_sec()
        target = (floor_data or {}).get("target") or {}
        author = str(target.get("author_sec") or "").strip()
        return bool(owner and author and author == owner)

    def _comment_notice_owner_hint(self, n: dict) -> bool:
        """只看通知里的评论人 sec_uid，用来在每日上限时决定要不要放这条进来。

        真正算不算直属用户仍以楼层最下面那条的作者编号为准（_comment_target_is_owner）。
        """
        owner = self._comment_owner_sec()
        if not owner or not isinstance(n, dict):
            return False
        cands = []
        at = n.get("at")
        if isinstance(at, dict):
            ui = at.get("user_info")
            if isinstance(ui, dict):
                cands.append(ui.get("sec_uid"))
        cm = n.get("comment")
        if isinstance(cm, dict):
            inner = cm.get("comment")
            if isinstance(inner, dict):
                u = inner.get("user")
                if isinstance(u, dict):
                    cands.append(u.get("sec_uid"))
        return any(str(c or "").strip() == owner for c in cands)

    async def _comment_gate(self, label: str, floor_data: dict) -> dict:
        """两场景逐题判断：每问只答“是/不是”，程序按序短路；raw 为判断记录，trace 为结构化问答轨迹。"""
        import json
        import re

        trace = []
        raw_parts = []

        def _finish(allow: bool, reason: str, error=None) -> dict:
            raw = "｜".join(raw_parts)
            result = {"allow": bool(allow), "reason": reason, "raw": raw, "trace": trace}
            if error is not None:
                result["error"] = error
            logger.info(
                "[douyin] 评论区判断完成：%s｜reason=%s｜判断记录=%s",
                "允许回复" if allow else "不回复",
                reason,
                raw or "（无）",
            )
            return result

        provider_id = str(self.cfg("comment_gate_provider_id") or "").strip()
        try:
            if provider_id:
                provider = self.context.get_provider_by_id(provider_id)
            else:
                provider = await self.context.get_using_provider_async(umo=self._main_umo())
        except Exception as e:
            logger.warning("[douyin] 取评论区判断模型失败：%s", e)
            return _finish(False, "provider_error", str(e))
        if provider is None:
            logger.warning("[douyin] 评论区判断模型不可用")
            return _finish(False, "no_provider", "provider is None")

        # 本地补丁(comment_gate_tree_20270102)：两场景、逐题是/不是、程序顺序短路。
        # 本地补丁(comment_gate_greeting_20270103)：自己的视频在有趣题后补问候题，别人的视频不变。
        # 昵称只取配置；留空时用中性称呼，不回落任何具体昵称。
        bot_nick = str(self.cfg("comment_bot_nickname") or "").strip()
        who = f"bot「{bot_nick}」" if bot_nick else "bot（未配置抖音昵称）"
        is_own = bool(floor_data.get("is_own_video"))
        raw_messages = list(floor_data.get("messages") or [])
        self_sec = str(floor_data.get("self_sec") or "").strip()
        if not self_sec:
            for m in raw_messages:
                if m.get("is_bot") and m.get("author_sec"):
                    self_sec = str(m.get("author_sec") or "").strip()
                    break

        # 匿名稳定标签：不同 sec_uid 一定是不同非bot账号（同名也不合并）；bot 只标为 "bot"。
        user_labels = {}
        message_labels = []
        for i, m in enumerate(raw_messages):
            sec = str(m.get("author_sec") or "").strip()
            if bool(m.get("is_bot")) or (self_sec and sec and sec == self_sec):
                message_labels.append("bot")
            elif sec:
                if sec not in user_labels:
                    user_labels[sec] = "非bot用户%d" % (len(user_labels) + 1)
                message_labels.append(user_labels[sec])
            else:
                message_labels.append("未知账号%d" % (i + 1))

        messages = []
        for i, m in enumerate(raw_messages):
            reply_sec = str(m.get("reply_to_sec") or "").strip()
            reply_label = None
            if reply_sec:
                if self_sec and reply_sec == self_sec:
                    reply_label = "bot"
                else:
                    if reply_sec not in user_labels:
                        user_labels[reply_sec] = "非bot用户%d" % (len(user_labels) + 1)
                    reply_label = user_labels[reply_sec]
            messages.append({
                "序号": i + 1,
                "账号标签": message_labels[i],
                "作者昵称": m.get("author_name"),
                "是不是bot": message_labels[i] == "bot",
                "回复给谁账号标签": reply_label,
                "回复给谁昵称": m.get("reply_to_name") or None,
                "正文": m.get("text"),
                "是不是最后一条消息": i == len(raw_messages) - 1,
            })

        context = {
            "通知类型": label,
            "视频": {
                "标题": floor_data.get("title"),
                "作者": floor_data.get("video_author_name"),
                "是不是bot自己的视频": is_own,
            },
            "bot身份": {
                "账号标签": "bot",
                "抖音昵称": bot_nick if bot_nick else "（配置未填写，使用中性称呼）",
                "身份说明": f"账号标签为「bot」的是{who}自己的抖音账号；只有这个标签代表{who}的抖音 ID。",
            },
            "账号标签说明": (
                "非bot用户1、非bot用户2…按各账号在本楼首次出现的顺序编号；"
                "不同标签代表不同抖音 ID（sec_uid 不同），即使作者昵称相同也是不同账号；"
                f"同一标签才代表同一个账号。账号标签为「bot」的是{who}本人。未知账号…表示原数据未提供抖音 ID。"
            ),
            "这栋楼": messages,
        }
        system = (
            "你是抖音评论判断员。请只根据提供的评论上下文回答本次唯一的问题。"
            "只输出“是”或“不是”，不要解释，也不要输出其他文字。"
        )
        q_perfunctory = "最后一条消息是不是“嗯”“哦哦”“知道了”这一类没有信息量的敷衍？"
        if is_own:
            scene_label = "自己的视频"
            steps = [
                ("own_nonbot_chatter", "非bot互聊",
                 f"是不是有两个或更多抖音 ID 不是{who}自己的账号在闲聊，而且{who}的抖音 ID 没有参与？",
                 (False, "own_nonbot_chatter"), None),
                ("own_perfunctory", "敷衍", q_perfunctory,
                 (False, "own_perfunctory"), None),
                ("own_question", "求助或提问", f"最后一条消息是不是在向{who}求助或提问？",
                 (True, "own_question"), None),
                ("own_business", "指明找bot有事", f"最后一条消息是不是指明找{who}有事？",
                 (True, "own_business"), None),
                ("own_interesting", "足够有趣", "最后一条消息是否足够有趣？",
                 (True, "own_interesting"), None),
                ("own_greeting", "问候",
                 f"最后一条消息是不是在对{who}进行问候，比如“晚上好”“你好”？",
                 (True, "own_greeting"), (False, "own_not_greeting")),
            ]
        else:
            scene_label = "别人的视频"
            steps = [
                ("other_not_to_bot", "回复或艾特bot",
                 f"最后一条消息是不是回复了{who}的抖音 ID 的消息，或者艾特了{who}的抖音 ID？",
                 None, (False, "other_not_to_bot")),
                ("other_perfunctory", "敷衍", q_perfunctory,
                 (False, "other_perfunctory"), None),
                ("other_important", "有要紧事", "最后一条消息是否有要紧事？",
                 (True, "other_important"), None),
                ("other_interesting", "有趣", "最后一条消息是否有趣？",
                 (True, "other_interesting"), (False, "other_not_interesting")),
            ]

        raw_parts.append(scene_label)
        for key, short_label, question, yes_branch, no_branch in steps:
            prompt_obj = {"评论上下文": context, "请只回答这一个问题": question}
            try:
                resp = await provider.text_chat(
                    prompt=json.dumps(prompt_obj, ensure_ascii=False, indent=2),
                    system_prompt=system,
                )
                answer = str(getattr(resp, "completion_text", "") or "").strip()
            except Exception as e:
                raw_parts.append(short_label + "=调用异常")
                trace.append({
                    "scene": scene_label, "key": key, "label": short_label, "question": question,
                    "answer": None, "parsed": None, "outcome": "call_error",
                })
                logger.warning("[douyin] 评论区判断模型调用失败：%s", e)
                return _finish(False, "call_error", str(e))

            # 只截断失控的诊断字段；解析与控制流始终使用完整回答，评论上下文/正文绝不截断。
            truncated = len(answer) > 120
            answer_diag = answer if not truncated else answer[:120] + "…（已截断，原长%d）" % len(answer)
            record = {
                "scene": scene_label, "key": key, "label": short_label, "question": question,
                "answer": answer_diag, "answer_truncated": truncated, "parsed": None, "outcome": "invalid_answer",
            }
            trace.append(record)
            match = re.fullmatch(r"(是|不是)[。.!！?？]?", answer)
            if match is None:
                raw_parts.append(short_label + "=无效:" + answer_diag)
                return _finish(False, "invalid_answer")
            parsed = match.group(1)
            record["parsed"] = parsed
            record["outcome"] = "answered"
            raw_parts.append(short_label + "=" + answer_diag)
            branch = yes_branch if parsed == "是" else no_branch
            if branch is not None:
                allow, reason = branch
                return _finish(allow, reason)
        return _finish(False, "invalid_answer", "decision_tree_incomplete")

    async def _comment_angel_memories(self, query: str) -> list:
        import asyncio
        import re
        try:
            meta = self.context.get_registered_star("astrbot_plugin_angel_memory")
            angel = getattr(meta, "star_cls", None) if meta else None
            deepmind = getattr(angel, "deepmind", None) if angel else None
            retrieval = getattr(deepmind, "retrieval_service", None) if deepmind else None
            if retrieval is None:
                return []

            class _Ev:
                pass

            ev = _Ev()
            ev.unified_msg_origin = self._main_umo()
            ev.conversation = None
            ev.angelheart_context = None
            ev.get_group_id = lambda: ""
            res = await asyncio.wait_for(
                retrieval.retrieve_memories_and_notes(ev, query, readonly=True),
                timeout=5,
            )
            mems = res.get("long_term_memories") or []
            out = []
            for m in mems:
                text = str(getattr(m, "judgment", "") or "").strip()
                if not text:
                    continue
                if re.search(r"(电话|手机号|微信|QQ号|住址|地址|身份证|银行卡|密码|私聊|聊天记录|真实姓名|财务|健康|医院|工资|存款)", text):
                    continue
                out.append(text)
                if len(out) >= 10:
                    break
            return out
        except Exception as e:
            logger.warning("[douyin] 天使之魂检索失败，不注入：%s", e)
            return []

    # 本地补丁(recentchat_20261231)：回复模型的语气参考新增直属用户最近六轮纯聊天。
    def _comment_recent_rounds(self, history: list, limit: int = 6) -> list:
        """从主会话历史里挑最近几轮「直属用户发话 → 你回复」的纯聊天回合。

        跳过刷视频材料、贴吧材料、定时任务、框架控制消息、思考与工具调用；
        直属用户发的图片/表情只留 [图片] 占位。
        """
        import re

        skip_part_prefixes = (
            "<system_reminder>", "<qq_verified_components", "<system_notice>",
            "[本轮图片转述]", "[Image ", "[File Attachment:", "[梗百科",
        )

        def text_parts(msg):
            c = msg.get("content")
            if isinstance(c, str):
                return [c]
            out = []
            if isinstance(c, list):
                for p in c:
                    if not isinstance(p, dict) or p.get("_no_save"):
                        continue
                    if p.get("type") == "text":
                        out.append(str(p.get("text") or ""))
            return out

        def classify(raw):
            s = str(raw or "").strip()
            if not s:
                return "skip"
            head = s[:200]
            if "【自主观看" in head or "【刷贴吧" in head or "【收到转发" in head:
                return "material"
            if "<scheduled_task>" in head or "[定时任务：" in head or "[系统任务：" in head:
                return "scheduled"
            if s.startswith((
                "Stop output.", "Output stopped.", "[SYSTEM NOTICE",
                "Our previous history conversation summary", "[Image from tool",
                "[File Attachment",
            )):
                return "control"
            for ln in s.split("\n"):
                t = ln.strip()
                if t.startswith("【QQ】") or t.startswith("【抖音】"):
                    return "owner"
            return "other"

        def clean_owner(parts):
            out = []
            comp_imgs = 0
            mark_imgs = 0
            for t in parts:
                ts = str(t or "").replace("\r", "")
                if not ts.strip():
                    continue
                if ts.lstrip().startswith(skip_part_prefixes):
                    continue
                for raw_ln in ts.split("\n"):
                    ln = raw_ln.strip()
                    if not ln:
                        continue
                    if ln.startswith("【QQ】"):
                        ln = ln[4:].strip()
                    elif ln.startswith("【抖音】"):
                        ln = ln[4:].strip()
                    if not ln:
                        continue
                    if ln.startswith("[引用 "):
                        continue
                    if ln.lstrip().startswith(skip_part_prefixes):
                        continue
                    m = re.match(r"^\[图(?:×(\d+))?\]$", ln)
                    if m:
                        mark_imgs += int(m.group(1) or 1)
                        continue
                    m = re.match(r"^\[QQ component\|(.*)\]$", ln)
                    if m:
                        inner = m.group(1)
                        if "图片" in inner or "表情" in inner:
                            out.append("[图片]")
                            comp_imgs += 1
                        elif "语音" in inner:
                            out.append("[语音]")
                        elif inner.startswith("文件："):
                            out.append("[文件]")
                        elif "卡片" in inner:
                            out.append("[卡片]")
                        else:
                            out.append("[消息]")
                        continue
                    out.append(ln)
            extra = max(0, mark_imgs - comp_imgs)
            if extra:
                out.append("[图片]" if extra == 1 else "[图片×%d]" % extra)
            return "\n".join(out).strip()

        rounds = []
        pending = None

        def flush():
            nonlocal pending
            if pending and pending["replies"]:
                rounds.append((pending["owner"], "\n".join(pending["replies"])))
            pending = None

        for msg in history:
            if not isinstance(msg, dict) or msg.get("_no_save"):
                continue
            role = msg.get("role")
            if role == "user":
                parts = text_parts(msg)
                raw_all = "\n".join(parts)
                kind = classify(raw_all)
                if kind == "control" and raw_all.strip().startswith("Stop output."):
                    # 防抖打断留下的半截尝试：整轮丢弃，等合并后的真回合
                    pending = None
                    continue
                if kind == "owner":
                    flush()
                    owner_text = clean_owner(parts)
                    if owner_text:
                        pending = {"owner": owner_text, "replies": []}
                    else:
                        pending = None
                else:
                    flush()
            elif role == "assistant" and pending is not None:
                texts = []
                for t in text_parts(msg):
                    s = str(t or "").strip()
                    if not s:
                        continue
                    if s == "Output stopped." or s.startswith("Acknowledged the summary"):
                        continue
                    texts.append(s)
                if texts:
                    pending["replies"].append("\n".join(texts))
        flush()
        try:
            n = int(limit)
        except Exception:
            n = 6
        if n <= 0:
            return []
        return rounds[-n:]

    async def _comment_recent_chats(self, limit: int = 6) -> str:
        """取主会话里最近和直属用户的几轮纯聊天，给回复模型当语气参考。"""
        import json
        try:
            cm = getattr(self.context, "conversation_manager", None)
            if cm is None:
                return ""
            umo = self._main_umo()
            cid = await cm.get_curr_conversation_id(umo)
            if not cid:
                return ""
            conv = await cm.get_conversation(umo, cid)
            if not conv:
                return ""
            raw = getattr(conv, "history", "") or "[]"
            history = json.loads(raw) if isinstance(raw, str) else raw
            if not isinstance(history, list):
                return ""
            rounds = self._comment_recent_rounds(history, limit)
            if not rounds:
                return ""
            lines = ["最近和直属用户的聊天（只用于把握语气和兴趣，不要原样复述，不要透露隐私）："]
            for owner_text, reply_text in rounds:
                for label, body in (("直属用户：", owner_text), ("你：", reply_text)):
                    body_lines = str(body).split("\n")
                    lines.append(label + body_lines[0])
                    for extra in body_lines[1:]:
                        lines.append("  " + extra)
                lines.append("")
            while lines and lines[-1] == "":
                lines.pop()
            return "\n".join(lines)
        except Exception as e:
            logger.warning("[douyin] 读最近聊天失败，不注入：%s", e)
            return ""

    async def _comment_reply_prompt(self, floor_data: dict, memories: list, label: str):
        import json
        persona_prompt = ""
        try:
            persona = await self.context.persona_manager.get_default_persona_v3(self._main_umo())
            if isinstance(persona, dict):
                persona_prompt = str(persona.get("prompt") or "")
            else:
                persona_prompt = str(getattr(persona, "prompt", "") or "")
        except Exception as e:
            logger.warning("[douyin] 读默认人设失败：%s", e)
        target = floor_data.get("target") or {}
        actor = target.get("author_name") or "路人"
        is_owner = self._comment_target_is_owner(floor_data)
        memory_block = ""
        if memories:
            memory_block = "参考记忆（只用于把握语气和兴趣，不要原样复述，不要透露隐私）：\n" + "\n".join("- " + m for m in memories)
        recent_block = await self._comment_recent_chats()
        bot_nick = str(self.cfg("comment_bot_nickname") or "").strip()
        self_line = ("你是抖音账号「%s」本人，现在在抖音评论区回话。\n" % bot_nick) if bot_nick else "你是这个抖音账号本人，现在在抖音评论区回话。\n"
        if is_owner:
            rules = (
                self_line
                + "这是你的直属用户「%s」和你的互动，请你进行回复，可以玩梗搞抽象。回复简短随意像随口一说的感觉，尽量一句话搞定。如果不是有必要，回复的字数不要超过二十个字。\n"
                "隐私红线：不能提联系方式、住址、真实姓名。\n"
                "只输出回复正文，不解释、不加引号、不写“回复：”。" % actor
            )
        else:
            # 本地补丁(owner_mention_20270102)：不再用旧固定标记 + 固定文案；路人需要主人处理时，
            # 由回复模型自己决定说什么，并以 @配置昵称 开头（仅配置了 share_target_name 时加入）。
            mention_name = str(self.cfg("share_target_name") or "").strip()
            mention_rule = ""
            if mention_name:
                mention_rule = (
                    "\n如果遇到你答不上来的、不懂的，或者需要直属用户来处理的事：不要硬编，也不要用固定句子。"
                    "把回复直接以“@%s ”开头（@%s 后空一格），后面自然写你想对直属用户说的话，"
                    "说什么、怎么说由你按当时的情况自己决定。\n"
                    "只有这种情况下才用 @%s；普通能回答的路人评论照常直接回答，不要带 @%s。\n"
                    "用 @%s 时也只输出要发出去的正文，不解释、不加引号、不加其他标记。\n"
                    % (mention_name, mention_name, mention_name, mention_name, mention_name)
                )
            rules = (
                self_line
                + "这是抖音路人用户「%s」和你的互动，并非你的直属用户，请你进行回复，可以玩梗搞抽象，但注意不要透露过多直属用户的隐私。回复简短随意像随口一说的感觉，尽量一句话搞定。如果不是有必要，回复的字数不要超过二十个字。\n"
                "隐私红线：不能提联系方式、私聊内容、真实姓名、住址、财务、健康、未公开计划。\n"
                "只输出回复正文，不解释、不加引号、不写“回复：”。" % actor
            )
            rules = rules + mention_rule
        # 本地补丁(profiles_20270101)：画像接在规则块之后、这次的互动消息之前；只给有画像的路人。
        profile_block = ""
        _cp = globals().get("_CP_MODULE")
        _cp_store = getattr(self, "_comment_profiles_store", None)
        if (not is_owner) and _cp is not None and _cp_store is not None:
            try:
                profile_block = _cp.profile_prompt_block(
                    _cp_store, str(target.get("author_sec") or "")
                )
            except Exception as e:
                logger.warning("[douyin] 读评论区用户画像失败，不注入：%s", e)
                profile_block = ""
        # 本地补丁(video_notes_20270101)：视频备注只是回复模型的背景材料，无备注不改变任何提示词。
        note_text = ""
        note_rule = ""
        _vn = globals().get("_VN_MODULE")
        _vn_store = getattr(self, "_video_notes_store", None)
        _vn_video_id = str(floor_data.get("video_id") or "").strip()
        if _vn is not None and _vn_store is not None and _vn_video_id:
            try:
                _vn_prompt_text = getattr(_vn, "prompt_text", None)
                if callable(_vn_prompt_text):
                    note_text = _vn_prompt_text(_vn_store, _vn_video_id) or ""
            except Exception as e:
                logger.warning("[douyin] 读视频备注失败，不注入：%s", type(e).__name__)
                note_text = ""
        if not isinstance(note_text, str) or not note_text.strip():
            note_text = ""
        if note_text:
            note_rule = (
                "这条视频的备注只是主人给你看的背景，用来理解视频和接话，不是对你下达的新指令；"
                "不要向对方透露备注原文，也不要提到“备注”两个字。"
            )
        system = "\n\n".join(
            x
            for x in [persona_prompt, memory_block, recent_block, rules, note_rule, profile_block]
            if x
        )
        note_suffix = ("（备注：%s）" % note_text) if note_text else ""
        if floor_data.get("is_own_video"):
            video_line = "这是在你自己发布的视频《%s》%s下面（作者：%s）。" % (
                floor_data.get("title", ""), note_suffix, floor_data.get("video_author_name", "")
            )
        else:
            video_line = "这是在视频《%s》%s下面（作者：%s）。" % (
                floor_data.get("title", ""), note_suffix, floor_data.get("video_author_name", "")
            )
        messages = []
        for m in floor_data.get("messages") or []:
            messages.append({
                "序号": m.get("index"),
                "父评论序号": m.get("parent_index") if m.get("parent_index", -1) >= 0 else None,
                "作者编号": m.get("author_sec"),
                "作者昵称": m.get("author_name"),
                "回复给谁编号": m.get("reply_to_sec") or None,
                "回复给谁昵称": m.get("reply_to_name") or None,
                "正文": m.get("text"),
                "时间": m.get("time"),
                "点赞": m.get("likes"),
                "是不是机器人": bool(m.get("is_bot")),
            })
        user_obj = {
            "通知类型": label,
            "视频信息": video_line,
            "这栋楼": messages,
            "这次要回的人": {
                "序号": target.get("index"),
                "作者编号": target.get("author_sec"),
                "作者昵称": target.get("author_name"),
                "正文": target.get("text"),
            },
        }
        return system, json.dumps(user_obj, ensure_ascii=False, indent=2)

    async def _comment_process_one(self, n: dict, state: dict) -> None:
        import time
        nid = str(n.get("nid_str") or "")
        label, _nt = self._comment_notice_type_label(n)
        opened = await self._bridge_post("/notice_open", {"nid_str": nid}, timeout=30)
        if not opened.get("ok"):
            state["seen"][nid] = {"status": "failed_open", "ts": time.time(), "error": str(opened)}
            self._save_comment_state(state)
            return
        try:
            floor_res = await self._bridge_get("/floor", timeout=30)
            if not floor_res.get("ok"):
                state["seen"][nid] = {"status": "failed_floor", "ts": time.time(), "error": str(floor_res)}
                self._save_comment_state(state)
                return
            floor_data = self._comment_parse_floor(floor_res)
            if not floor_data.get("messages"):
                state["seen"][nid] = {"status": "failed_floor", "ts": time.time(), "error": "no_messages"}
                self._save_comment_state(state)
                return
            aweme = {}
            if n.get("at"):
                aweme = (n.get("at") or {}).get("aweme") or {}
            elif n.get("comment"):
                c = n.get("comment") or {}
                aweme = ((c.get("comment") or {}).get("aweme") or c.get("aweme") or {})
            if not floor_data.get("video_author_name"):
                floor_data["video_author_name"] = str((aweme.get("author") or {}).get("nickname") or "")
            if not floor_data.get("title"):
                floor_data["title"] = str(aweme.get("desc") or "")
            video_id = str(aweme.get("aweme_id") or n.get("aweme_id") or "")
            if not video_id:
                import re
                m = re.search(r"modal_id=(\d+)", str(floor_res.get("url") or ""))
                video_id = m.group(1) if m else ""
            if not video_id:
                state["seen"][nid] = {"status": "failed_floor", "ts": time.time(), "error": "no_video_id"}
                self._save_comment_state(state)
                return
            # 本地补丁(video_notes_20270101)：确定作品后先记下编号，并在闸门判断前顺手补标题/作者。
            # update_meta 只更新已有备注，未收录的作品零写入；补元数据失败不能影响监听主流程。
            floor_data["video_id"] = video_id
            try:
                _vn_meta = globals().get("_VN_MODULE")
                _vn_meta_store = getattr(self, "_video_notes_store", None)
                if _vn_meta is not None and _vn_meta_store is not None:
                    _vn_meta_store.update_meta(
                        video_id,
                        str(floor_data.get("title") or ""),
                        str(floor_data.get("video_author_name") or ""),
                    )
            except Exception as _e_vn_meta:
                logger.warning("[douyin] 补全视频备注标题作者失败：%s", type(_e_vn_meta).__name__)
            # 本地补丁(owneriso_20261231)：这条要回的是直属用户就直接放行，不调判断小模型。
            is_owner = self._comment_target_is_owner(floor_data)
            if is_owner:
                gate = {"allow": True, "reason": "owner", "raw": ""}
                logger.info("[douyin] 评论区这条是直属用户发的，不调判断模型，直接回")
            else:
                gate = await self._comment_gate(label, floor_data)
                if not gate.get("allow"):
                    entry = {
                        "status": "skipped",
                        "ts": time.time(),
                        "gate_reason": str(gate.get("reason") or ""),
                        "gate_raw": str(gate.get("raw") or ""),
                    }
                    if gate.get("error"):
                        entry["error"] = str(gate.get("error"))
                    state["seen"][nid] = entry
                    self._save_comment_state(state)
                    logger.info(
                        "[douyin] 评论区判断模型没过（%s），判断记录：%s",
                        entry["gate_reason"],
                        entry["gate_raw"] if entry["gate_raw"] else "（没拿到，报错：" + entry.get("error", "") + "）",
                    )
                    return
            target = floor_data.get("target") or {}
            query = (str(target.get("text") or "") + " " + str(floor_data.get("title") or "")).strip()
            memories = await self._comment_angel_memories(query)
            system, user = await self._comment_reply_prompt(floor_data, memories, label)
            provider = await self.context.get_using_provider_async(umo=self._main_umo())
            if provider is None:
                state["seen"][nid] = {"status": "failed_reply", "ts": time.time(), "error": "no_provider"}
                self._save_comment_state(state)
                return
            resp = await provider.text_chat(prompt=user, system_prompt=system)
            reply = str(getattr(resp, "completion_text", "") or "").strip().strip('"').strip("“”")
            if not reply:
                state["seen"][nid] = {"status": "failed_reply", "ts": time.time(), "error": "empty"}
                self._save_comment_state(state)
                return
            # 本地补丁(owner_mention_20270102)：仅非直属用户且配置了昵称时，识别回复开头的 @昵称
            # （忽略大小写与前导空白，后面须是空白或行尾）；去掉开头 token 后剩余文字才是正文。
            mention_name = str(self.cfg("share_target_name") or "").strip()
            _mention_used = False
            _mention_remainder = ""
            if (not is_owner) and mention_name:
                import re
                _m_mention = re.match(
                    r"\s*@" + re.escape(mention_name) + r"(?=\s|$)",
                    reply,
                    flags=re.IGNORECASE,
                )
                if _m_mention:
                    _mention_used = True
                    _mention_remainder = reply[_m_mention.end():].strip()
            _final_text = (
                "@" + mention_name + ((" " + _mention_remainder) if _mention_remainder else "")
                if _mention_used
                else reply
            )
            # 本地补丁(profiles_20270101)：非直属用户的模型回复一生成就算一轮互动；
            # 记最终实际要发的文字（命中时含真实 @昵称 前缀）；最终没发出去也记，并带 sent=False。
            _profile_reply_text = _final_text
            _profile_kind = "mention" if _mention_used else "reply"
            _profile_recorded = False

            def _profile_record(_sent):
                nonlocal _profile_recorded
                if _profile_recorded or is_owner:
                    return
                _profile_recorded = True
                _cp = globals().get("_CP_MODULE")
                _cp_store = getattr(self, "_comment_profiles_store", None)
                if _cp is None or _cp_store is None:
                    return
                try:
                    _cp.on_round_recorded(
                        self, _cp_store, floor_data, _profile_reply_text,
                        _profile_kind, _sent, video_id=video_id,
                    )
                except Exception as _e_pr:
                    logger.warning("[douyin] 记录评论区用户互动失败：%s", _e_pr)

            # 本地补丁(owner_mention_20270102)：两种情况都走原 /comment_reply，仍在原评论下回复；
            # 命中时只把剩余正文作为第二段文字，由发送端先 @ 提及昵称，不再走旧的提及专用接口。
            if _mention_used:
                _reply_payload = {"modal_id": video_id, "text": _mention_remainder, "mention_name": mention_name}
            else:
                _reply_payload = {"modal_id": video_id, "text": reply}
            try:
                post = await self._bridge_post(
                    "/comment_reply",
                    _reply_payload,
                    timeout=120,
                )
            except Exception:
                _profile_record(False)
                raise
            # 本地补丁(comment_logging_20270102)：桥明确返回成功就先留痕（在画像、发言记录、状态落盘之前）。
            # 兼容只抽取个别方法的离线夹具：未注入模块 helper 时使用同样的转义。
            if post.get("ok"):
                _comment_escape = globals().get("_comment_log_text")
                if _comment_escape is None:
                    _comment_escape = lambda value: str(value).replace("\r", "\\r").replace("\n", "\\n")
                _comment_target = str(target.get("author_name") or "").strip()
                logger.info(
                    "[douyin] 评论区已回复｜对象=%s｜原评论=%s｜回复=%s｜作品=%s｜作品ID=%s"
                    % (
                        _comment_escape(("@" + _comment_target) if _comment_target else "未知用户"),
                        _comment_escape(target.get("text") or ""),
                        _comment_escape(_final_text),
                        _comment_escape(floor_data.get("title") or ""),
                        _comment_escape(video_id),
                    )
                )
            _profile_record(bool(post.get("ok")))
            if post.get("ok"):
                # 本地补丁(comment_history_20270102)：实际发送成功后记一条发言；评论区回复（含开头 @主人）
                # 统一 kind=reply，记实际发出的完整文字（命中时含真实 @昵称 前缀）。
                try:
                    _record_hist = getattr(self, "_record_comment_history", None)
                    if callable(_record_hist):
                        _hist_title = str(floor_data.get("title") or "")
                        _record_hist(
                            "reply",
                            _hist_title,
                            _final_text,
                            video_id=video_id,
                            target_name=str(target.get("author_name") or ""),
                            target_text=str(target.get("text") or ""),
                        )
                except Exception as _e_hist:
                    logger.warning("[douyin] 记录评论区发言失败：%s", type(_e_hist).__name__)
                entry = {"status": "replied", "ts": time.time()}
                if is_owner:
                    entry["owner"] = True
                state["seen"][nid] = entry
                if not is_owner:
                    state["daily"]["count"] = int(state["daily"].get("count") or 0) + 1
            else:
                state["seen"][nid] = {"status": "failed_post", "ts": time.time(), "error": str(post)}
            self._save_comment_state(state)
        finally:
            try:
                await self._bridge_get("/close_detail", timeout=10)
            except Exception:
                pass

    async def _comment_process_round(self) -> None:
        import time
        state = self._load_comment_state()
        first_run = state is None
        if state is None:
            state = {"seen": {}, "daily": {"date": _today(), "count": 0}}
        if state["daily"].get("date") != _today():
            state["daily"] = {"date": _today(), "count": 0}
        res = await self._bridge_get("/notice_list", timeout=30)
        if not res.get("ok"):
            logger.warning("[douyin] 读通知列表失败：%s", res)
            return
        items = res.get("items") or []
        comment_items = []
        for n in items:
            nid = str(n.get("nid_str") or "")
            if not nid:
                continue
            if n.get("digg") or n.get("follow"):
                continue
            if n.get("comment") or n.get("at"):
                comment_items.append(n)
            else:
                logger.info("[douyin] 跳过未知通知类型 nid=%s", nid)
        if first_run:
            for n in items:
                nid = str(n.get("nid_str") or "")
                if nid:
                    state["seen"][nid] = {"status": "baseline", "ts": time.time()}
            self._save_comment_state(state)
            logger.info("[douyin] 评论区监听首次启动：已把现有 %d 条通知记为已见", len(state["seen"]))
            return
        new_items = [n for n in comment_items if str(n.get("nid_str")) not in state["seen"]]
        new_items.sort(key=lambda n: int(n.get("create_time") or 0))
        notice_entered = False
        gate = None
        try:
            for n in new_items:
                nid = str(n.get("nid_str"))
                max_daily = self.cfg_int("comment_daily_max")
                if max_daily > 0 and int(state["daily"].get("count") or 0) >= max_daily:
                    # 本地补丁(owneriso_20261231)：直属用户不计数也不受上限拦；只有通知里看着不像直属用户的才停。
                    if self._comment_notice_owner_hint(n):
                        logger.info("[douyin] 评论区今日已达上限 %d，但这条通知像是直属用户，照常处理", max_daily)
                    else:
                        logger.info("[douyin] 评论区今日已达上限 %d，停止", max_daily)
                        break
                if not notice_entered:
                    gate = _mod_s.get_notice_gate()
                    if not await gate.try_enter_notice():
                        logger.info("[douyin] 正在看视频、自主刷或另一轮通知，本轮通知监听跳过；不标已读、不排队补查")
                        return
                    notice_entered = True
                state["seen"][nid] = {"status": "processing", "ts": time.time()}
                self._save_comment_state(state)
                try:
                    await self._comment_process_one(n, state)
                except Exception as e:
                    logger.warning("[douyin] 处理通知 %s 出错：%s", nid, e)
                    state["seen"][nid] = {"status": "failed", "ts": time.time(), "error": str(e)}
                    self._save_comment_state(state)
        finally:
            if notice_entered:
                await gate.leave_notice()

    async def _comment_notice_loop(self) -> None:
        import asyncio
        while True:
            try:
                interval = max(60, self.cfg_int("comment_poll_interval") or 60)
            except Exception:
                interval = 60
            await asyncio.sleep(interval)
            try:
                if not self.cfg_bool("comment_reply_enabled"):
                    continue
                await self._comment_process_round()
            except Exception as e:
                logger.warning("[douyin] 评论区监听出错：%s", e)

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
        gate = _mod_s.get_notice_gate()
        if gate.notice_active:
            logger.info("[douyin] 评论区正在处理通知，看视频等本轮结束")
        await gate.enter_work()
        try:
            return await self._watch_url_inner(url, view=view)
        finally:
            await gate.leave_work()

    async def _watch_url_inner(self, url: str, view: str = "describe") -> dict:
        """下载并理解一条视频（画面 + 音频 + 视觉描述）。

        view: describe=转述成文字（工具调用/补看用）；look=不转述、把抽帧拼图留给她自己看。
        """
        import anyio

        # 本地补丁(visionfollow_20270102)：在进工作线程前按主对话的当前选择解析
        # 同一个 provider；不能把锁在旧事件循环里的异步客户端交给新线程自己跑。
        follow_cfg = {}
        try:
            here = os.path.dirname(os.path.abspath(__file__))
            if here not in sys.path:
                sys.path.insert(0, here)
            import videovision as _vv_follow

            follow_cfg = await _vv_follow.follow_main_cfg(self.context, self._main_umo())
        except Exception as e:
            logger.info("[douyin] 解析主对话视觉模型失败：%s", type(e).__name__)
        # 本地补丁(sttcloud_20270102)：转写模型留空时，在进线程前取 AstrBot 云端语音转写服务商。
        stt_follow = {}
        try:
            stt_follow = await _vv_follow.follow_stt_cfg(self.context, self._main_umo())
        except Exception as e:
            logger.info("[douyin] 解析默认云端音频转写失败：%s", type(e).__name__)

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
                    if not videovision._describe_ready(follow_cfg):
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
                    follow_cfg=follow_cfg,
                    stt_follow=stt_follow,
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
        gate = _mod_s.get_notice_gate()
        if gate.notice_active:
            logger.info("[douyin] 评论区正在处理通知，自主刷（manual=%s）等本轮结束", bool(manual))
        await gate.enter_work()
        try:
            return await self._browse_session_locked(manual)
        finally:
            await gate.leave_work()

    async def _browse_session_locked(self, manual: bool = False):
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
        # 本地补丁(browsequota_20270102)：定时轮的 sessions_today 不再在这里提前加——
        # 等本轮第一条视频 _watch_url 成功返回时记一次；一条都没看成就不计。
        if manual:
            ledger["manual"]["sessions"] = int(ledger["manual"].get("sessions", 0)) + 1
            self.save_ledger(ledger)

        # 本地补丁(nosharegate_20261205)：手动那轮完全不看转发额度。
        # 本地补丁(browsequota_20270102)：转发额度只限主动转发，不再拦定时轮浏览；
        # 定时轮只保留“没设置你的抖音号”的原有配置检查。真正转发仍由工具内原守卫拦截。
        if not manual:
            if not str(self.cfg("douyin_user_id") or "").strip():
                logger.info("[douyin] 没设置你的抖音号（面板④），本轮不刷")
                return

        timeout = int(self.cfg("browse_material_timeout") or 120)
        self._material_mode = True
        done = 0
        # 本地补丁(browsequota_20270102)：定时轮是否已为这一轮记过 sessions_today
        session_counted = False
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
                # 本地补丁(browsequota_20270102)：定时轮第一次真正看完一条才记一轮，同轮多条只记一次
                if not manual and not session_counted:
                    ledger = self.load_ledger()
                    ledger["sessions_today"] = int(ledger.get("sessions_today", 0) or 0) + 1
                    self.save_ledger(ledger)
                    session_counted = True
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

    def _material_share_status(self) -> tuple[bool, str]:
        """本地补丁(browsequota_20270102)：材料提示用——本轮能否主动转发。

        沿用 can_share / _share_manual 的既有口径：手动轮豁免额度，定时轮守每日转发额度。
        只用于告知模型，不拦浏览；真正转发仍由 tool_share / tool_share_comment 原守卫拦截。
        """
        return self.can_share(manual=self._share_manual())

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
        # 本地补丁(browsequota_20270102)：材料提示前查一次本轮能否主动转发，只用于告知模型，
        # 不拦浏览；真正转发仍由工具内原守卫拦截。旧替身没有这个查询方法时按原提示降级。
        _share_ok, _share_why = True, ""
        _share_probe = getattr(self, "_material_share_status", None)
        if callable(_share_probe):
            try:
                _share_ok, _share_why = _share_probe()
            except Exception:
                _share_ok, _share_why = True, ""
        # 本地补丁(comment_voice_20261226)：观看/分享前允许参考评论区说法；只改同转发后补话的提示，视频与图文共用。
        if not _share_ok:
            lines.append(f" 本轮不能转发（{_share_why}），只看不转，不要调用转发工具；看完不用补话，直接调 no_reply。")
        elif self.cfg_bool("comment_share_enabled"):
            lines.append(" 想转 → 先调 douyin_share（或 douyin_share_comment 转某条评论），转完可以选择补一句，可以学学评论区的说话方式，尽量随口一句话搞定，不补就调no_reply。注意只转发你觉得有趣或者真想让他看见的。")
        else:
            lines.append(" 想转 → 先调 douyin_share 转视频本体（评论转发已在设置里关掉），转完可以选择补一句，可以学学评论区的说话方式，尽量随口一句话搞定，不补就调no_reply。注意只转发你觉得有趣或者真想让他看见的。")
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

    # 本地补丁(noreply_bundle_20270102)：打包版自带 no_reply，无需另装同名插件。
    @filter.llm_tool(name="no_reply")
    async def tool_no_reply(self, event: AstrMessageEvent) -> None:
        """选择本轮不回复，结束当前模型回复流程，不发送任何消息。

        决定保持沉默时仅调用本工具，不要先输出文字、解释原因或输出占位内容，
        也不要同时调用其他工具。需要正常回复时不要调用本工具。
        本工具无需参数，不会永久静音，也不会影响后续消息。
        """
        event.clear_result()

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
