"""QQ 与抖音共用一份对话上下文：打标 + 合并。

原本是独立的 astrbot_plugin_shared_context（打标逻辑更早来自 astrbot_plugin_platform_tag），
2026-12-03 并进抖音插件做子模块，面板里只留一个插件。两件事：

1. 打标：给 QQ 侧消息加【QQ】前缀。两边共用一份历史后，靠它分清哪句来自 QQ。
2. 合并：把 QQ 与抖音两个 umo 的「当前对话」都指向同一个 conversation id，
   于是两边说的话写进同一份历史。

不注册自己的 Star，由 main.py 实例化后挂钩子；状态存在本插件自己的 plugin_data 里，
首次运行会从老插件的 state.json 迁入 shared_id，保证历史不丢。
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
# 本地补丁(gracefulmerge_20261203)：默认不再兜底到任何具体 QQ 会话；
# 用户不填 shared_qq_umo 就优雅跳过合并，想合并的在面板里填自己的会话。
DEFAULT_QQ_UMO = ""
LEGACY_STATE_PLUGIN = "astrbot_plugin_shared_context"
WORK_MODE_PLUGIN = "astrbot_plugin_work_mode"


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
        """从老的独立插件迁一次 state，主要是 shared_id（换 id 等于换一段历史）。"""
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
    def qq_umo(self) -> str:
        try:
            u = str(self.owner.cfg("shared_qq_umo") or "").strip()
        except Exception:
            u = ""
        return u or DEFAULT_QQ_UMO

    def umos(self) -> list:
        out = []
        for u in (self.owner._douyin_umo(), self.qq_umo):
            u = str(u or "").strip()
            if u and u not in out:
                out.append(u)
        return out

    def _cm(self):
        return getattr(self.owner.context, "conversation_manager", None)

    def _work_active(self) -> bool:
        """工作模式开着时不要覆盖它，否则会把工作对话顶掉。"""
        try:
            from astrbot.core.star.star_tools import StarTools

            path = os.path.join(StarTools.get_data_dir(WORK_MODE_PLUGIN), "state.json")
            with open(path, encoding="utf-8") as f:
                return bool(json.load(f).get("work"))
        except Exception:
            return False

    # ---------------- 合并 ----------------

    async def _resolve_shared_id(self, cm) -> str:
        """拿到真正可用的共享对话 id；被删了就新建一个顶上。"""
        cid = str(self.state.get("shared_id") or "")
        if not cid:
            cid = ""
        if cid:
            try:
                if await cm.get_conversation(self.umos()[0], cid) is not None:
                    return cid
            except Exception as e:
                logger.warning("[douyin] 共享上下文：读对话 %s 失败 %s", cid[:8], e)
                return cid
        try:
            new_cid = await cm.new_conversation(self.umos()[0])
            self.state["shared_id"] = new_cid
            self._save()
            logger.warning("[douyin] 共享上下文：共享对话不存在，新建 %s", str(new_cid)[:8])
            return new_cid
        except Exception as e:
            logger.warning("[douyin] 共享上下文：新建对话失败 %s", e)
            return cid

    async def apply(self) -> int:
        cm = self._cm()
        if cm is None:
            return 0
        # 本地补丁(autopatch_20261203)：核心缺 share430 补丁（未生效/打不上）时
        # 合并禁用——原版 4.30 三道 umo 校验会让跨平台共用对话每条消息都报错。
        if not getattr(self.owner, "_merge_core_ready", True):
            logger.warning(
                "[douyin] 共享上下文：AstrBot 核心缺 share430 补丁（未生效或打不上），合并禁用；重启 AstrBot 或见 README"
            )
            return 0
        umos = self.umos()
        if len(umos) < 2:
            # 本地补丁(gracefulmerge_20261203)：没配 QQ 会话就优雅跳过，不报半合并错误
            logger.info("[douyin] 共享上下文：未配置要合并的 QQ 会话，跳过合并")
            return 0
        cid = await self._resolve_shared_id(cm)
        done = 0
        for umo in umos:
            try:
                await cm.switch_conversation(umo, cid)
                done += 1
            except Exception as e:
                logger.warning("[douyin] 共享上下文：切换 %s 失败：%s", umo, e)
        if done != len(umos):
            logger.error(
                "[douyin] 共享上下文：只切成 %d/%d，现在是半合并状态，发 /合并上下文 再试",
                done,
                len(umos),
            )
        else:
            logger.info("[douyin] 共享上下文：%d 个会话已指向 %s", done, cid[:8])
        return done

    async def boot(self) -> None:
        if not self.enabled:
            return
        if self._work_active():
            logger.info("[douyin] 共享上下文：当前是工作模式，跳过合并")
            return
        try:
            await self.apply()
        except Exception as e:
            logger.warning("[douyin] 共享上下文：启动合并失败 %s", e)

    # ---------------- 打标 ----------------

    def should_tag(self, event) -> bool:
        # 本地补丁(ctxslim_20261203)：只有真的在合并（配了 QQ 会话）才打标——
        # 没合并时前缀只是噪音。原来的合并开关/打标开关两个面板项已撤，
        # 语义合并成一条：配了 QQ 会话 = 合并 + 打标，没配 = 两者都不做。
        if not self.enabled or len(self.umos()) < 2:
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
        cm = self._cm()
        shared = str(self.state.get("shared_id") or "")
        lines = [
            f"合并开关：{'开' if self.enabled else '关'}",
            f"共享对话：{shared[:8] if shared else '（还没有）'}",
        ]
        if cm is not None:
            for umo in self.umos():
                try:
                    cid = await cm.get_curr_conversation_id(umo)
                    mark = "✓ 共享" if shared and str(cid) == shared else "✗ 独立"
                    lines.append(f"{umo.split(':')[0]}：{str(cid)[:8]} {mark}")
                except Exception as e:
                    lines.append(f"{umo.split(':')[0]}：读取失败 {type(e).__name__}")
        return "\n".join(lines)
