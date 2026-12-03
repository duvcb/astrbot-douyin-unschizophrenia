"""AstrBot 4.30 核心补丁自动安装（share430）。

本地补丁(autopatch_20261203)：QQ 与抖音共用同一对话，依赖 AstrBot 4.30 原版
没有的三处校验放宽（见仓库 docs 里的补丁记录）。插件加载时自动检测并按精确
文本打补丁；官方升级冲掉补丁后，下次加载自动重打；版本漂移打不上时返回
失败详情，由 shared_context 优雅禁用合并。

只动合并必需的 5 处（cancel_quiet / librosa shim 属锦上添花，不打）。
"""

from __future__ import annotations

import os
import shutil

MARKER = "本地补丁(share430)"

# 每处补丁：file 相对 core/astrbot/core；before = 4.30.0-beta.2 原版文本；
# after = 打补丁后的文本（与活着的核心逐一核对过）。
PATCHES = [
    {
        "id": "share430-1a",
        "file": os.path.join("astr_agent_runtime", "runtime.py"),
        "before": (
            "        if (\n"
            "            session_id is None\n"
            "            or conversation is None\n"
            "            or conversation.umo != umo\n"
            "            or self.subagents.store.find_native_conversation(umo, session_id)\n"
            "            is not None\n"
            "        ):\n"
            '            raise ValueError("Agent conversation is missing or belongs to another UMO")\n'
        ),
        "after": (
            "        # 本地补丁(share430)：允许多个 umo（QQ/抖音）共用同一个对话。\n"
            "        # 原版在此校验 conversation.umo == umo，跨平台入口会被拒。\n"
            "        if (\n"
            "            session_id is None\n"
            "            or conversation is None\n"
            "            or self.subagents.store.find_native_conversation(umo, session_id)\n"
            "            is not None\n"
            "        ):\n"
            '            raise ValueError("Agent conversation is missing or belongs to another UMO")\n'
        ),
        "markers": 1,
    },
    {
        "id": "share430-1b",
        "file": os.path.join("astr_agent_runtime", "runtime.py"),
        "before": (
            "                self._sessions[(profile, session_id)] = session\n"
            "            elif session.umo != umo:\n"
            '                raise ValueError("Agent session belongs to another UMO")\n'
            "            return session\n"
        ),
        "after": (
            "                self._sessions[(profile, session_id)] = session\n"
            "            # 本地补丁(share430)：共用对话时直接复用已打开的 session，\n"
            "            # 其 umo 仍是最初打开它的平台，后续写入也归到该 umo。\n"
            "            return session\n"
        ),
        "markers": 1,
    },
    {
        "id": "share430-1c",
        "file": "conversation_mgr.py",
        "before": (
            "        if snapshot is None or (\n"
            "            unified_msg_origin is not None\n"
            "            and snapshot.conversation.umo != unified_msg_origin\n"
            "        ):\n"
            '            raise ValueError("Conversation is not accessible")\n'
        ),
        "after": (
            "        # 本地补丁(share430)：跨平台共用对话时，调用方 umo 与对话归属不必一致。\n"
            "        if snapshot is None:\n"
            '            raise ValueError("Conversation is not accessible")\n'
        ),
        "markers": 1,
    },
    {
        "id": "share430-1d",
        "file": "conversation_mgr.py",
        "before": (
            "        target = await self.db.get_conversation_by_id(conversation_id)\n"
            "        if target is None or target.user_id != unified_msg_origin:\n"
            '            raise ValueError("Conversation not found or inaccessible")\n'
        ),
        "after": (
            "        target = await self.db.get_conversation_by_id(conversation_id)\n"
            "        # 本地补丁(share430)：允许把某个 umo 指向另一个 umo 名下的对话。\n"
            "        if target is None:\n"
            '            raise ValueError("Conversation not found or inaccessible")\n'
        ),
        "markers": 1,
    },
    {
        "id": "share430-2",
        "file": os.path.join("agent", "runtime.py"),
        "before": (
            "        if self._closed:\n"
            '            raise ValueError("Agent session is closed")\n'
            "        if input.event.unified_msg_origin != self.umo:\n"
            '            raise ValueError("Agent input belongs to another UMO")\n'
        ),
        "after": (
            "        if self._closed:\n"
            '            raise ValueError("Agent session is closed")\n'
            "        # 本地补丁(share430)：多个 umo 共用同一对话时，允许各自的输入进入本 session。\n"
            "        # 输出仍走 input 自己的 event（present_turn 用 turn.input.event 投递），\n"
            "        # 同一对话的写入由本 session 的执行锁串行化。\n"
            "        if input.event.unified_msg_origin != self.umo:\n"
            "            logger.debug(\n"
            '                "Agent input umo mismatch (shared conversation): %s != %s",\n'
            "                input.event.unified_msg_origin,\n"
            "                self.umo,\n"
            "            )\n"
        ),
        "markers": 1,
    },
]


def core_root() -> str:
    """核心代码根：插件在 core/data/plugins/xxx，核心在 core/astrbot/core。"""
    here = os.path.dirname(os.path.abspath(__file__))
    data = os.path.dirname(os.path.dirname(here))  # .../core/data
    return os.path.join(os.path.dirname(data), "astrbot", "core")


def _read(path: str) -> str:
    with open(path, "rb") as f:
        return f.read().decode("utf-8")


def _write(path: str, text: str, crlf: bool) -> None:
    data = text.replace("\n", "\r\n") if crlf else text
    with open(path, "wb") as f:
        f.write(data.encode("utf-8"))


def detect() -> dict:
    """逐补丁报告：installed（本补丁的补后文本在）/ stock（原版文本在）/ drift。

    本地补丁(autopatchb_20261203)：同一文件里有多个补丁（runtime.py 两处、
    conversation_mgr.py 两处），不能按"文件里有没有标记"判断——兄弟补丁的
    标记会糊弄过去。改为逐补丁全文比对。
    """
    root = core_root()
    out = {}
    for p in PATCHES:
        path = os.path.join(root, p["file"])
        pid = p["id"]
        try:
            raw = _read(path)
        except Exception:
            out[pid] = "missing-file"
            continue
        crlf = "\r\n" in raw
        after = p["after"].replace("\n", "\r\n") if crlf else p["after"]
        before = p["before"].replace("\n", "\r\n") if crlf else p["before"]
        if after in raw:
            out[pid] = "installed"
        elif before in raw:
            out[pid] = "stock"
        else:
            out[pid] = "drift"
    return out


def is_patched() -> bool:
    d = detect()
    return bool(d) and all(v == "installed" for v in d.values())


def ensure() -> dict:
    """检测→（必要时）自动打→复检。返回给调用方决定合并是否可用。

    installed_before=True  → 进程启动前核心就打过，合并可直接用
    installed_before=False → 本次打了补丁也只写进了文件，进程里还是旧代码，
                              调用方应禁用合并并提示重启。
    """
    st = detect()
    installed_before = bool(st) and all(v == "installed" for v in st.values())
    applied: list[str] = []
    failed: dict[str, str] = {}
    if not installed_before:
        root = core_root()
        for p in PATCHES:
            pid = p["id"]
            path = os.path.join(root, p["file"])
            try:
                raw = _read(path)
                crlf = "\r\n" in raw
                after = p["after"].replace("\n", "\r\n") if crlf else p["after"]
                before = p["before"].replace("\n", "\r\n") if crlf else p["before"]
                if after in raw:
                    continue
                if before not in raw:
                    failed[pid] = "drift"
                    continue
                bak = path + ".bak_share430_autopatch"
                if not os.path.exists(bak):
                    shutil.copy2(path, bak)
                new = raw.replace(before, after, 1)
                _write(path, new, crlf)
                applied.append(pid)
            except Exception as e:
                failed[pid] = f"error: {type(e).__name__}"
        st = detect()
        if not (bool(st) and all(v == "installed" for v in st.values())):
            failed.update({k: v for k, v in st.items() if v != "installed"})
    return {
        "installed_before": installed_before,
        "applied": applied,
        "failed": failed,
        "status": detect(),
    }
