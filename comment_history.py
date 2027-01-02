# -*- coding: utf-8 -*-
"""抖音发言记录（本地补丁 comment_history_20270102）。

纯标准库模块，由 main.py 按路径加载。只保存发送方明确成功（ok=True）的发言：
1. 自主刷里的普通评论 kind=comment；
2. 评论区监听里的普通回复 kind=reply；
3. 历史兼容 kind=mention（旧版 [不会] 转发的 @主人 评论）；当前评论区回复（含开头 @主人的回复）统一 kind=reply、记录实际正文。
"""

from __future__ import annotations

import copy
import json
import logging
import os
import time
import uuid

_log = logging.getLogger("astrbot")

FILE_NAME = "comment_history.json"
MAX_RECORDS = 200
_VERSION = 1
_KINDS = ("comment", "reply", "mention")


class CommentHistoryError(Exception):
    """可以直接展示给用户的校验错误。"""


def _to_float(value) -> float:
    try:
        return float(value if value is not None else 0.0)
    except Exception:
        return 0.0


def _as_str(value) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return str(value)


class CommentHistoryStore:
    """一个 JSON 文件保存全部发言记录，按写入顺序从旧到新，写盘走原子替换。"""

    def __init__(self, data_dir):
        self.data_dir = str(data_dir)
        os.makedirs(self.data_dir, exist_ok=True)
        self.path = os.path.join(self.data_dir, FILE_NAME)
        self._data = {"version": _VERSION, "records": []}
        self._load()

    # ---------------- 读写文件 ----------------

    def _load(self) -> None:
        if not os.path.isfile(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict) or not isinstance(data.get("records"), list):
                raise ValueError("结构不对")
            records = []
            for rec in data["records"]:
                clean = self._clean_record(rec)
                if clean is not None:
                    records.append(clean)
            # 按时间稳定升序后再截尾：保留最新 200 条，同 ts 保持写入先后。
            records.sort(key=lambda r: _to_float(r.get("ts")))
            if len(records) > MAX_RECORDS:
                records = records[-MAX_RECORDS:]
            self._data = {"version": _VERSION, "records": records}
        except Exception as e:
            # 文件坏了不能悄悄覆盖：先改名留底，再从空账开始。
            bad = self.path + ".corrupt-" + str(int(time.time()))
            try:
                os.replace(self.path, bad)
                _log.warning("[douyin] 发言记录文件损坏，已改名留底：%s（%s）", bad, e)
            except Exception:
                _log.warning("[douyin] 发言记录文件读取失败：%s", e)
            self._data = {"version": _VERSION, "records": []}

    @staticmethod
    def _clean_record(rec):
        """坏单条返回 None（跳过）；缺字段补空，字段固定且类型尽量规整。"""
        if not isinstance(rec, dict):
            return None
        rid = rec.get("id")
        if not isinstance(rid, str) or not rid.strip():
            return None
        kind = rec.get("kind")
        if kind not in _KINDS:
            return None
        text = rec.get("text", "")
        if text is None:
            text = ""
        if not isinstance(text, str):
            return None
        is_reply = kind == "reply"
        is_mention = kind == "mention"
        return {
            "id": rid,
            "ts": _to_float(rec.get("ts", 0.0)),
            "kind": kind,
            "video_id": _as_str(rec.get("video_id", "")),
            "video_title": _as_str(rec.get("video_title", "")),
            "text": text,
            "target_name": _as_str(rec.get("target_name", "")) if is_reply else "",
            "target_text": _as_str(rec.get("target_text", "")) if is_reply else "",
            "mention_name": _as_str(rec.get("mention_name", "")) if is_mention else "",
        }

    def _save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(self._data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    # ---------------- 记录读写 ----------------

    def record(
        self,
        kind,
        video_title,
        text,
        video_id="",
        target_name="",
        target_text="",
        mention_name="",
        now=None,
    ) -> dict:
        if kind not in _KINDS:
            raise CommentHistoryError("发言类型不正确")
        if not isinstance(text, str):
            raise CommentHistoryError("发言正文必须是文字")
        body = text.strip()
        if not body:
            raise CommentHistoryError("发言正文不能为空")
        ts = _to_float(time.time() if now is None else now)
        existing = {r.get("id") for r in self._data.setdefault("records", []) if isinstance(r, dict)}
        rid = str(int(ts * 1000)) + uuid.uuid4().hex[:8]
        while rid in existing:
            rid = str(int(ts * 1000)) + uuid.uuid4().hex[:8]
        is_reply = kind == "reply"
        is_mention = kind == "mention"
        rec = {
            "id": rid,
            "ts": ts,
            "kind": kind,
            "video_id": _as_str(video_id),
            "video_title": _as_str(video_title),
            "text": body,
            "target_name": _as_str(target_name) if is_reply else "",
            "target_text": _as_str(target_text) if is_reply else "",
            "mention_name": _as_str(mention_name) if is_mention else "",
        }
        records = self._data.setdefault("records", [])
        records.append(rec)
        if len(records) > MAX_RECORDS:
            records = records[-MAX_RECORDS:]
            self._data["records"] = records
        self._save()
        return copy.deepcopy(rec)

    def list_records(self) -> list[dict]:
        records = self._data.setdefault("records", [])
        return [copy.deepcopy(r) for r in reversed(records[-MAX_RECORDS:]) if isinstance(r, dict)]

    def delete_record(self, record_id) -> bool:
        if not isinstance(record_id, str) or not record_id.strip():
            raise CommentHistoryError("记录编号不正确")
        records = self._data.setdefault("records", [])
        for idx, rec in enumerate(records):
            if isinstance(rec, dict) and rec.get("id") == record_id:
                records.pop(idx)
                self._save()
                return True
        return False
