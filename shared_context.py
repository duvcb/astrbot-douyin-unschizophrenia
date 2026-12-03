"""身份统一：抖音侧消息以 QQ 的身份进同一份对话 + 【QQ】打标。

原本是独立的 astrbot_plugin_shared_context（打标逻辑更早来自 astrbot_plugin_platform_tag），
2026-12-03 并进抖音插件做子模块。2026-12-04 起合并方式升级为「身份统一」：

1. 绑定：面板 shared_qq_umo 填一个 QQ 会话 umo（格式 平台:私聊:对方ID），
   适配器把抖音事件的 unified_msg_origin 直接覆写成它——在 AstrBot 眼里
   抖音消息生来就是那个 QQ 会话的消息，同一 umo、同一对话，核心的归属
   校验天然全过，不再需要任何核心补丁或指针切换。
2. 打标：给 QQ 侧消息加【QQ】前缀；抖音侧消息由适配器预打【抖音】，
   打标钩子只认 aiocqhttp 平台名，两边不会互相误打。

不注册自己的 Star，由 main.py 实例化后挂钩子；旧 state 文件保留（shared_id
已无用处），改面板配置即时生效，无需重启。
"""

from __future__ import annotations

import json
import os
import re

try:  # 允许脱离 AstrBot 单独跑测试
    from astrbot.api import logger
except Exception:  # pragma: no cover
    import logging

    logger = logging.getLogger("douyin-shared-context")

QQ_PLATFORM = "aiocqhttp"
TAG = "【QQ】"
# 这些整句命令不能被加前缀，否则命令/工作模式匹配不到
TAG_SKIP_COMMANDS = {"切工作", "切日常", "当前模式", "工作模式", "日常模式"}
LEGACY_STATE_PLUGIN = "astrbot_plugin_shared_context"
_VALID_MTYPES = ("FriendMessage", "GroupMessage")


def valid_session_str(s: str) -> bool:
    """身份 umo 必须是 平台:类型:会话 三段，类型取值合法。"""
    parts = str(s or "").strip().split(":", 2)
    return (
        len(parts) == 3
        and bool(parts[0].strip())
        and parts[1] in _VALID_MTYPES
        and bool(parts[2].strip())
    )


class SharedContext:
    def __init__(self, owner):
        self.owner = owner
        self.state_path = os.path.join(owner.data_dir, "shared_context.json")
        self.state = self._load()

    # ---------------- 状态 ----------------

    def _load(self) -> dict:
        st: dict = {}
        try:
            with open(self.state_path, encoding="utf-8") as f:
                st = json.load(f) or {}
        except Exception:
            st = {}
        if not isinstance(st, dict):
            st = {}
        if not st:
            st = self._migrate_legacy()
            self.state = st
            if st:
                self._save()
        st.setdefault("enabled", True)
        return st

    def _migrate_legacy(self) -> dict:
        """从老的独立插件迁一次 state；旧 shared_id 在身份统一模式下已无用处。"""
        try:
            from astrbot.core.star.star_tools import StarTools

            old = os.path.join(StarTools.get_data_dir(LEGACY_STATE_PLUGIN), "state.json")
            with open(old, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict) and d.get("shared_id"):
                logger.info(
                    "[douyin] 共享上下文：已从旧插件迁入 state（%s）", str(d.get("shared_id"))[:8]
                )
                return d
        except Exception:
            pass
        return {}

    def _save(self) -> None:
        try:
            with open(self.state_path, "w", encoding="utf-8") as f:
                json.dump(self.state, f, ensure_ascii=False, indent=1)
        except Exception as e:
            logger.warning("[douyin] 共享上下文：保存状态失败 %s", e)

    # ---------------- 配置 ----------------

    @property
    def enabled(self) -> bool:
        try:
            if not bool(self.owner.cfg("shared_context_enabled")):
                return False
        except Exception:
            pass
        return bool(self.state.get("enabled", True))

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

    # ---------------- 绑定（原"合并"） ----------------

    async def apply(self) -> int:
        """本地补丁(idty_20261204)：指针切换已退役。

        身份统一模式下不存在跨 umo：抖音事件生来就带绑定身份，读写的
        就是那个 umo 名下现有的对话，无需（也不能）再 switch_conversation。
        保留本函数只为兼容旧调用点，恒返回 0。
        """
        if self.bound:
            logger.info(
                "[douyin] 共享上下文：身份统一生效（绑定 %s），无需指针切换",
                self.bound[:40],
            )
        else:
            logger.info("[douyin] 共享上下文：未配置绑定身份，抖音侧保持原生 umo")
        return 0

    async def boot(self) -> None:
        if not self.enabled:
            return
        try:
            await self.apply()
        except Exception as e:
            logger.warning("[douyin] 共享上下文：启动校准失败 %s", e)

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
        bare = re.sub(r"^(?:\[图片\]|\[视频\]|【[^】]*】)+", "", stripped).strip()
        if bare.startswith("/") or bare in TAG_SKIP_COMMANDS:
            return text
        if stripped.startswith(TAG):
            return text
        return TAG + text

    def tag(self, event) -> None:
        try:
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
