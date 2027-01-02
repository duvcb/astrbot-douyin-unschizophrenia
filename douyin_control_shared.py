"""抖音插件共用的纯函数。

main.py 与 adapter.py 是两个独立加载的模块（adapter 由 main 用 importlib
按文件路径加载），不能互相 import，所以两边都要用的小工具放在这里，
避免各写一份。
"""

from __future__ import annotations

import asyncio
import builtins
import weakref


# 平台名（本地补丁(a29_20261229)）：QQ 侧平台名只写一份，shared_context 与 main 都引用这里。
QQ_PLATFORM = "aiocqhttp"
_VALID_MTYPES = ("FriendMessage", "GroupMessage")


def valid_session_str(s: str) -> bool:
    """身份 umo 必须是 平台:类型:会话 三段，类型取值合法。

    本地补丁(a29_20261229)：原 shared_context / adapter._bound_session /
    main._inject_douyin_event 各写一份相同校验，统一收到这里，语义不变。
    """
    parts = str(s or "").strip().split(":", 2)
    return (
        len(parts) == 3
        and bool(parts[0].strip())
        and parts[1] in _VALID_MTYPES
        and bool(parts[2].strip())
    )


def likes_num(raw) -> int:
    """把「1.2万」「3456」「3.4w」折成数字，用来按点赞排序。"""
    t = str(raw or "").strip().replace(",", "")
    if not t:
        return 0
    mult = 1
    if t.endswith(("万", "w", "W")):
        mult = 10000
        t = t[:-1]
    try:
        return int(float(t) * mult)
    except Exception:
        return 0


def norm_view(v, default: str = "look") -> str:
    """看作品方式归一化（本地补丁(unifyview_20261203)）。

    describe = 视觉模型转述成文字，不发图；look = 拼图/配图直接进会话，不转述。
    旧的 both（文字+图一起发）退役——对她是重复输入，旧值按 look 处理。
    """
    v = str(v or default).strip().lower()
    if v == "both":
        return "look"
    return v if v in ("look", "describe") else default


def clean_title(title, limit: int = 60) -> str:
    """剥出作品标题那一行（本地补丁(fmtalign_20261204)）。

    两种输入都要伺候：
    - 推荐流卡片整块文本（多行）：@作者 / ·x天前 / 正文 / #话题 → 取正文行
    - 图文浮页 video-desc 的 innerText（多行）：@作者 / ·x天前 / 图文 / 正文
      / 汽水音乐:… → 跳过 @、· 和孤立的"图文"行，取正文行
    单行兜底：剥不出就返回第一行。
    """
    lines = [x.strip() for x in str(title or "").splitlines() if x.strip()]
    body = [
        x for x in lines
        if not x.startswith(("@", "·")) and x != "图文"
    ]
    pick = body[0] if body else (lines[0] if lines else "")
    return pick.strip()[:limit]


class NoticeGate:
    """进程内异步读写门：旧看视频/自主刷可并行，评论通知只在无人使用时独占。

    这不是把旧视频互相串行：多个旧任务会同时计入 active_work；
    只有通知处理真正开始后，新来的旧任务才等待这一轮通知结束。
    """

    def __init__(self) -> None:
        self.active_work = 0
        self.waiting_work = 0
        self.notice_active = False
        self._cond = asyncio.Condition()

    async def enter_work(self) -> None:
        """进入旧任务；通知独占时等待，取消会撤回 waiting_work 计数。"""
        async with self._cond:
            while self.notice_active:
                self.waiting_work += 1
                try:
                    await self._cond.wait()
                finally:
                    self.waiting_work -= 1
            self.active_work += 1

    async def leave_work(self) -> None:
        """一项旧任务结束：归还它的使用计数并唤醒等待者。"""
        async with self._cond:
            if self.active_work > 0:
                self.active_work -= 1
            self._cond.notify_all()

    async def try_enter_notice(self) -> bool:
        """非阻塞尝试通知独占；有旧任务在用时立刻返回 False。"""
        async with self._cond:
            if self.notice_active or self.active_work != 0:
                return False
            self.notice_active = True
            return True

    async def leave_notice(self) -> None:
        """释放通知独占，并唤醒等这一轮结束的旧任务。"""
        async with self._cond:
            if not self.notice_active:
                return
            self.notice_active = False
            self._cond.notify_all()

    def snapshot(self) -> dict:
        """返回只读计数快照，供诊断与测试。"""
        return {
            "active_work": self.active_work,
            "waiting_work": self.waiting_work,
            "notice_active": self.notice_active,
        }


_NOTICE_GATE_REGISTRY_ATTR = "_astrbot_douyin_notice_gate_registry"


def get_notice_gate() -> NoticeGate:
    """按当前运行的事件循环取进程内共享的 NoticeGate。

    main 与 adapter 各自加载本文件，模块全局并不共享；把注册表挂到 builtins，
    两份副本便按同一个 loop 拿到同一个对象。弱键注册表让不同的 asyncio.run
    自动隔离，不会把上一次循环的任务状态带进下一次。
    """
    loop = asyncio.get_running_loop()
    registry = getattr(builtins, _NOTICE_GATE_REGISTRY_ATTR, None)
    if registry is None:
        registry = weakref.WeakKeyDictionary()
        setattr(builtins, _NOTICE_GATE_REGISTRY_ATTR, registry)
    gate = registry.get(loop)
    if gate is None:
        gate = NoticeGate()
        registry[loop] = gate
    return gate
