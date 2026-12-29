"""身份统一：抖音侧消息以 QQ 的身份进同一份对话 + 【QQ】打标。

原本是独立的 astrbot_plugin_shared_context（打标逻辑更早来自 astrbot_plugin_platform_tag），
2026-12-03 并进抖音插件做子模块。2026-12-04 起合并方式升级为「身份统一」：

1. 绑定：面板 shared_qq_umo 填一个 QQ 会话 umo（格式 平台:FriendMessage:对方ID
   或 平台:GroupMessage:对方ID；类型名是 FriendMessage/GroupMessage），
   适配器把抖音事件的 unified_msg_origin 直接覆写成它——在 AstrBot 眼里
   抖音消息生来就是那个 QQ 会话的消息，同一 umo、同一对话，核心的归属
   校验天然全过，不再需要任何核心补丁或指针切换。
2. 打标：给 QQ 侧消息加【QQ】前缀；抖音侧消息由适配器预打【抖音】，
   打标钩子只认 aiocqhttp 平台名，两边不会互相误打。

不注册自己的 Star，由 main.py 实例化后挂钩子；旧状态文件与启动校准空壳已删
（本地补丁(b06_20261229)：插件不再读写旧 JSON 状态，enabled 只看面板配置
shared_context_enabled，默认共享），改面板配置即时生效，无需重启。
"""

from __future__ import annotations

import importlib.util as _ilu_s
import os
import re

# 安全审查要求（2026-12-04）：logger 必须且只能从 astrbot.api 导入，
# 不再用 try/except 回退到 Python 内置 logging。
from astrbot.api import logger

# 同目录公共函数（本地补丁(a29_20261229)）：校验与会话平台名统一来自
# douyin_control_shared.py，按文件路径 + 唯一模块名加载，避免 sys.modules 缓存旧版。
_sp_s = os.path.join(os.path.dirname(os.path.abspath(__file__)), "douyin_control_shared.py")
_spec_s = _ilu_s.spec_from_file_location("douyin_control_shared_sharedctx", _sp_s)
_mod_s = _ilu_s.module_from_spec(_spec_s)
_spec_s.loader.exec_module(_mod_s)
valid_session_str = _mod_s.valid_session_str
QQ_PLATFORM = _mod_s.QQ_PLATFORM

TAG = "【QQ】"
# 本地补丁(tieba_digest_20261218)：刷贴吧插件交给助手的模拟私信保持原开头，
# 不能像真人 QQ 消息一样加【QQ】，否则固定标记不再是第一个字符。
TIEBA_DIGEST_START = "【刷贴吧：插件注入】"
# 这些整句命令不能被加前缀，否则命令/工作模式匹配不到
# 本地补丁(a29_20261229)：补上只有兼容入口/查询、没有身份覆写的两条裸命令，
# 否则 QQ 侧裸命令被加【QQ】前缀后匹配不到；已无处理器的旧词不再列入。
TAG_SKIP_COMMANDS = {"切工作", "切日常", "当前模式", "工作模式", "日常模式",
                     "合并上下文", "上下文状态"}


class SharedContext:
    def __init__(self, owner):
        self.owner = owner

    # ---------------- 配置 ----------------

    @property
    def enabled(self) -> bool:
        # 本地补丁(b06_20261229)：旧状态开关已退役，只看面板配置，
        # 读不到时默认共享（True）；不再读写磁盘上的旧状态文件。
        try:
            return bool(self.owner.cfg("shared_context_enabled"))
        except Exception:
            return True

    @property
    def bound(self) -> str:
        """本地补丁(idty_20261204)：抖音侧绑定的身份 umo（原 shared_qq_umo）。"""
        try:
            u = str(self.owner.cfg("shared_qq_umo") or "").strip()
        except Exception:
            u = ""
        return u if valid_session_str(u) else ""

    def umos(self) -> list:
        b = self.bound
        return [b] if b else []

    # ---------------- 打标 ----------------

    def should_tag(self, event) -> bool:
        # 本地补丁(ctxslim_20261203)：只有配了绑定身份才打标——没绑时前缀只是噪音。
        # 身份统一后抖音事件报的平台名仍是 douyin（没借 QQ 的 meta），
        # 所以这里只认 QQ 平台名即可，两边不会互相误打。
        if not self.enabled or not self.bound:
            return False
        try:
            return str(event.get_platform_name() or "") == QQ_PLATFORM
        except Exception:
            return False

    def tag_text(self, text: str) -> str:
        """需要加前缀就返回新文本，否则原样返回。"""
        stripped = str(text or "").strip()
        if not stripped:
            return text
        if stripped.startswith(TIEBA_DIGEST_START):
            return text
        bare = re.sub(r"^(?:\[图片\]|\[视频\]|【[^】]*】)+", "", stripped).strip()
        if bare.startswith("/") or bare in TAG_SKIP_COMMANDS:
            return text
        if stripped.startswith(TAG):
            return text
        return TAG + text

    def tag(self, event) -> None:
        try:
            if event.get_extra("tieba_digest", False):
                return
            if not self.should_tag(event):
                return
            event.message_str = self.tag_text(getattr(event, "message_str", "") or "")
        except Exception as e:
            logger.debug("[douyin] 打标失败：%s", e)

    # ---------------- 状态 ----------------

    async def status(self) -> str:
        cm = getattr(getattr(self.owner, "context", None), "conversation_manager", None)
        b = self.bound
        lines = [
            f"模式：身份统一（同一 umo）{'，绑定生效' if b else ''}",
            f"绑定身份：{b if b else '（未配置，抖音侧保持原生 umo）'}",
            f"QQ 侧打标：{'开' if (self.enabled and b) else '关'}",
        ]
        if cm is not None and b:
            try:
                cid = await cm.get_curr_conversation_id(b)
                lines.append(f"当前对话：{str(cid)[:8] if cid else '（还没有）'}（抖音消息会直接进这份）")
            except Exception as e:
                lines.append(f"当前对话：读取失败 {type(e).__name__}")
        return "\n".join(lines)
