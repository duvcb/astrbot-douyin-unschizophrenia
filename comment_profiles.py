# -*- coding: utf-8 -*-
"""评论区路人用户画像（本地补丁 profiles_20270101）。

纯标准库模块，由 main.py 按路径加载。负责：
1. 持久化每个路人（按楼层里“这次要回的人”的作者编号 sec_uid）的互动回合、画像、总结次数；
2. 每成功生成一条模型回复记一轮，只留最近 10 轮；
3. 未总结回合达到 3 轮时，后台调模型生成/更新画像（旧画像 + 全部未总结回合，覆盖制）；
4. 给回复模型拼画像段、给只读面板提供列表数据。
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import time
import uuid

_log = logging.getLogger("astrbot")

FILE_NAME = "comment_user_profiles.json"
KEEP_ROUNDS = 10          # 只留最近 10 轮，更早的连记录一起删
SUMMARY_THRESHOLD = 3     # 未总结回合达到 3 轮才生成/更新画像
PROFILE_MAX_CHARS = 500   # 只写进提示词，程序不截断
MAX_PENDING_ROUNDS = 10   # 待总结回合里再给模型的上限（未总结回合数已由上面截断）

# 给画像模型的固定要求。更新是覆盖制：旧画像 + 新回合 → 一份新的完整画像。
PROFILE_SYSTEM_PROMPT = (
    "你负责给抖音账号维护一位评论区路人的画像。\n"
    "下面会给你这个人的旧画像（可能还没有）和新的互动回合。请写出一份最新画像，"
    "用来帮账号在这个人下次评论时更好地接话、把握分寸。\n"
    "画像里写：这个人的性格、特点（包括兴趣、说话风格、关于这个人的事实），"
    "以及和账号发生过什么互动（不重要的可以省略）。\n"
    "要求：\n"
    "1. 只根据给出的材料写，不要编造；拿不准的不要当成事实。\n"
    "2. 这是更新，不是追加：把旧画像和新的互动合在一起，重新写一份完整的新画像；"
    "新旧内容冲突时以新的互动为准。\n"
    "3. 字数上限 500 字：整份画像连同标点不超过 500 个字符。如果写不下，"
    "优先去掉不重要的事件和细节，保留稳定的性格、兴趣、说话方式和重要互动。\n"
    "4. 只输出画像正文，不要加标题、解释、引号或代码块。"
)


class CommentProfileStore:
    """一个 JSON 文件保存全部路人的画像和最近互动。"""

    def __init__(self, data_dir: str):
        os.makedirs(str(data_dir), exist_ok=True)
        self.path = os.path.join(str(data_dir), FILE_NAME)
        self._data = {"version": 1, "users": {}}
        self._load()

    # ---------------- 读写文件 ----------------

    def _load(self) -> None:
        if not os.path.isfile(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict) or not isinstance(data.get("users"), dict):
                raise ValueError("结构不对")
            self._data = data
            for sec, u in list(self._data["users"].items()):
                if not isinstance(u, dict):
                    self._data["users"].pop(sec, None)
                    continue
                u.setdefault("sec_uid", str(sec))
                u.setdefault("nickname", "")
                u.setdefault("profile", "")
                try:
                    u["summary_count"] = int(u.get("summary_count") or 0)
                except Exception:
                    u["summary_count"] = 0
                try:
                    u["profile_updated_at"] = float(u.get("profile_updated_at") or 0)
                except Exception:
                    u["profile_updated_at"] = 0.0
                try:
                    u["last_interaction_at"] = float(u.get("last_interaction_at") or 0)
                except Exception:
                    u["last_interaction_at"] = 0.0
                rounds = u.get("rounds")
                if not isinstance(rounds, list):
                    u["rounds"] = []
                else:
                    u["rounds"] = [r for r in rounds if isinstance(r, dict)]
        except Exception as e:
            # 文件坏了不能悄悄覆盖：先改名留底，再从空账开始。
            bad = self.path + ".corrupt-" + str(int(time.time()))
            try:
                os.replace(self.path, bad)
                _log.warning("[douyin] 用户画像文件损坏，已改名留底：%s（%s）", bad, e)
            except Exception:
                _log.warning("[douyin] 用户画像文件读取失败：%s", e)
            self._data = {"version": 1, "users": {}}

    def _save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def _get_user(self, sec: str) -> dict:
        users = self._data.setdefault("users", {})
        u = users.get(sec)
        if not isinstance(u, dict):
            u = {
                "sec_uid": sec,
                "nickname": "",
                "profile": "",
                "summary_count": 0,
                "profile_updated_at": 0.0,
                "last_interaction_at": 0.0,
                "rounds": [],
            }
            users[sec] = u
        return u

    # ---------------- 互动回合 ----------------

    def record_round(
        self,
        sec: str,
        nickname: str,
        video_title: str,
        user_comment: str,
        reply_text: str,
        kind: str = "reply",
        sent: bool = True,
        ts: float | None = None,
        video_id: str = "",
    ) -> dict | None:
        """记一轮互动；返回 {"entry": 这一轮, "pending": 当前未总结回合数}。"""
        sec = str(sec or "").strip()
        if not sec:
            return None
        now = float(ts if ts is not None else time.time())
        u = self._get_user(sec)
        nick = str(nickname or "").strip()
        if nick:
            u["nickname"] = nick
        rounds = u.setdefault("rounds", [])
        entry = {
            "id": "%d-%s" % (int(now * 1000), uuid.uuid4().hex[:8]),
            "ts": now,
            "video_id": str(video_id or ""),
            "video_title": str(video_title or "").strip(),
            "user_comment": str(user_comment or ""),
            "bot_reply": str(reply_text or ""),
            "reply_kind": "mention" if kind == "mention" else "reply",
            "sent": bool(sent),
            "summarized": False,
        }
        rounds.append(entry)
        rounds.sort(key=lambda r: float(r.get("ts") or 0))
        if len(rounds) > KEEP_ROUNDS:
            # 更早的不管有没有总结都删掉；未总结的只拿还留存的。
            del rounds[:-KEEP_ROUNDS]
        u["last_interaction_at"] = max(
            float(u.get("last_interaction_at") or 0), now
        )
        self._save()
        pending = sum(1 for r in rounds if not r.get("summarized"))
        return {"entry": copy.deepcopy(entry), "pending": pending}

    # ---------------- 画像 ----------------

    def get_profile(self, sec: str) -> str:
        u = self._data.get("users", {}).get(str(sec or "").strip())
        if not isinstance(u, dict):
            return ""
        return str(u.get("profile") or "").strip()

    def get_refresh_job(self, sec: str) -> dict | None:
        """未总结回合满 3 条时返回这次要送给画像模型的材料，否则 None。"""
        u = self._data.get("users", {}).get(str(sec or "").strip())
        if not isinstance(u, dict):
            return None
        pending = [
            copy.deepcopy(r)
            for r in (u.get("rounds") or [])
            if not r.get("summarized")
        ]
        if len(pending) < SUMMARY_THRESHOLD:
            return None
        return {
            "sec_uid": str(sec).strip(),
            "old_profile": str(u.get("profile") or "").strip(),
            "summary_count": int(u.get("summary_count") or 0),
            "rounds": pending[:MAX_PENDING_ROUNDS],
        }

    def apply_profile(
        self, sec: str, round_ids: list, new_profile: str, expected_count: int | None = None
    ) -> bool:
        """成功生成的新画像覆盖旧画像；只把这次喂进去的回合标为已总结。"""
        sec = str(sec or "").strip()
        text = str(new_profile or "").strip()
        if not sec or not text:
            return False
        u = self._data.get("users", {}).get(sec)
        if not isinstance(u, dict):
            return False
        if expected_count is not None and int(u.get("summary_count") or 0) != int(expected_count):
            # 期间画像已被另一次总结更新过，不拿旧材料算出的结果去覆盖。
            return False
        ids = set(str(x) for x in (round_ids or []))
        for r in u.get("rounds") or []:
            if str(r.get("id") or "") in ids:
                r["summarized"] = True
        u["profile"] = text
        u["summary_count"] = int(u.get("summary_count") or 0) + 1
        u["profile_updated_at"] = time.time()
        self._save()
        return True

    # ---------------- 面板 ----------------

    def list_users(self) -> list:
        out = []
        for sec, u in (self._data.get("users") or {}).items():
            if not isinstance(u, dict):
                continue
            rounds = []
            for r in u.get("rounds") or []:
                rounds.append({
                    "id": r.get("id"),
                    "ts": r.get("ts"),
                    "video_id": r.get("video_id") or "",
                    "video_title": r.get("video_title") or "",
                    "user_comment": r.get("user_comment") or "",
                    "bot_reply": r.get("bot_reply") or "",
                    "reply_kind": r.get("reply_kind") or "reply",
                    "sent": bool(r.get("sent", True)),
                    "summarized": bool(r.get("summarized")),
                })
            out.append({
                "sec_uid": str(u.get("sec_uid") or sec),
                "nickname": str(u.get("nickname") or ""),
                "profile": str(u.get("profile") or ""),
                "summary_count": int(u.get("summary_count") or 0),
                "profile_updated_at": float(u.get("profile_updated_at") or 0),
                "last_interaction_at": float(u.get("last_interaction_at") or 0),
                "rounds": rounds,
            })
        out.sort(key=lambda x: x["last_interaction_at"], reverse=True)
        return out


# ---------------- 给 main.py 用的回调 ----------------

def profile_prompt_block(store: CommentProfileStore, sec: str) -> str:
    """有画像才返回要注入的段落；没有画像返回空串。"""
    text = store.get_profile(sec)
    if not text:
        return ""
    return "这个用户的画像：\n" + text


def _clean_model_output(raw) -> str:
    s = str(raw or "").strip()
    if s.startswith("```"):
        lines = s.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        s = "\n".join(lines).strip()
    s = s.strip('"').strip("“”").strip()
    return s


def build_profile_prompt(job: dict) -> str:
    old = str(job.get("old_profile") or "").strip()
    lines = ["【旧画像】"]
    lines.append(old if old else "（还没有画像，这是第一次生成）")
    lines.append("")
    lines.append("【新的互动回合】")
    for i, r in enumerate(job.get("rounds") or [], 1):
        title = str(r.get("video_title") or "").strip() or "（没取到标题）"
        lines.append("回合%d" % i)
        lines.append("视频标题：" + title)
        lines.append("路人评论：" + str(r.get("user_comment") or "").strip())
        reply = str(r.get("bot_reply") or "").strip()
        if not r.get("sent", True):
            reply += "（这条回复最终没有成功发出）"
        lines.append("账号回复：" + reply)
        lines.append("")
    lines.append("请根据以上内容，输出更新后的完整画像（不超过500字）。")
    return "\n".join(lines).strip()


async def _generate_profile(owner, job: dict) -> str:
    """调画像模型；失败或空返回返回空串（调用方保留旧画像）。"""
    provider_id = ""
    try:
        provider_id = str(owner.cfg("comment_profile_provider_id") or "").strip()
    except Exception:
        provider_id = ""
    try:
        if provider_id:
            provider = owner.context.get_provider_by_id(provider_id)
        else:
            provider = await owner.context.get_using_provider_async(umo=owner._main_umo())
    except Exception as e:
        _log.warning("[douyin] 取用户画像模型失败：%s", e)
        return ""
    if provider is None:
        _log.warning("[douyin] 用户画像模型不可用（%s）", provider_id or "沿用回复模型")
        return ""
    prompt = build_profile_prompt(job)
    try:
        resp = await provider.text_chat(prompt=prompt, system_prompt=PROFILE_SYSTEM_PROMPT)
    except Exception as e:
        _log.warning("[douyin] 用户画像模型调用失败：%s", e)
        return ""
    text = _clean_model_output(getattr(resp, "completion_text", ""))
    if not text:
        _log.warning("[douyin] 用户画像模型返回空，保留旧画像")
        return ""
    return text


async def _refresh_profile(owner, sec: str) -> None:
    """后台把该用户所有留存且未总结的回合拿去总结；成功就覆盖旧画像。

    失败直接结束，不设定时重试；等这个人再有新回合时由 on_round_recorded 再次触发。
    """
    store = getattr(owner, "_comment_profiles_store", None)
    if store is None:
        return
    while True:
        job = store.get_refresh_job(sec)
        if not job:
            return
        text = await _generate_profile(owner, job)
        if not text:
            return
        ok = store.apply_profile(
            sec, [r.get("id") for r in job["rounds"]], text, expected_count=job["summary_count"]
        )
        if not ok:
            return
        _log.info(
            "[douyin] 评论区用户画像已更新 sec=%s 总结次数=%d 字数=%d",
            sec, job["summary_count"] + 1, len(text),
        )
        # 生成期间可能又攒了新回合，回到循环头再判断是否满 3 条。


def _schedule_refresh(owner, sec: str) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    tasks = getattr(owner, "_comment_profile_tasks", None)
    if tasks is None:
        tasks = {}
        try:
            setattr(owner, "_comment_profile_tasks", tasks)
        except Exception:
            return
    t = tasks.get(sec)
    if t is not None and not t.done():
        # 已有一个总结任务在跑；它收尾后会自己再看一遍未总结数量。
        return
    task = loop.create_task(_refresh_profile(owner, sec))
    tasks[sec] = task

    def _cleanup(done):
        if tasks.get(sec) is done:
            tasks.pop(sec, None)
        if not done.cancelled():
            exc = done.exception()
            if exc is not None:
                _log.warning("[douyin] 用户画像后台任务出错：%s", exc)

    task.add_done_callback(_cleanup)


def on_round_recorded(
    owner,
    store: CommentProfileStore,
    floor_data: dict,
    reply_text: str,
    kind: str,
    sent: bool,
    video_id: str = "",
) -> None:
    """main 在一条非直属用户的模型回复生成后调用（不管最终发没发出去）。"""
    try:
        target = (floor_data or {}).get("target") or {}
        sec = str(target.get("author_sec") or "").strip()
        if not sec or target.get("is_bot"):
            return
        res = store.record_round(
            sec=sec,
            nickname=str(target.get("author_name") or ""),
            video_title=str((floor_data or {}).get("title") or ""),
            user_comment=str(target.get("text") or ""),
            reply_text=str(reply_text or ""),
            kind=kind,
            sent=bool(sent),
            ts=time.time(),
            video_id=str(video_id or ""),
        )
        if res and res.get("pending", 0) >= SUMMARY_THRESHOLD:
            _schedule_refresh(owner, sec)
    except Exception as e:
        _log.warning("[douyin] 记录评论区用户互动失败：%s", e)
