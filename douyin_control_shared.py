"""抖音插件共用的纯函数。

main.py 与 adapter.py 是两个独立加载的模块（adapter 由 main 用 importlib
按文件路径加载），不能互相 import，所以两边都要用的小工具放在这里，
避免各写一份。
"""

from __future__ import annotations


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
