# -*- coding: utf-8 -*-
"""抖音视频备注（本地补丁 video_notes_20270101）。

纯标准库模块，由 main.py 按路径加载。负责：
1. 校验并持久化视频备注（一个作品最多一份）；
2. 解析用户粘贴的作品编号、完整链接、短链接或分享文案；
3. 给回复模型提供已保存的备注正文。
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import time
import urllib.parse

_log = logging.getLogger("astrbot")

FILE_NAME = "video_notes.json"
MAX_NOTE_CHARS = 500
_VERSION = 1

_VIDEO_ID_RE = re.compile(r"^\d{15,25}$")

# 只在抖音域名内找链接；链接允许不带协议，尾部只收 ASCII 字符，遇到中文/空白即停。
_URL_RE = re.compile(
    r"(?<![A-Za-z0-9_.@/=%?&-])"
    r"(?:(?:https?:)?//)?"
    r"(?:[A-Za-z0-9-]+\.)*(?:douyin\.com|iesdouyin\.com)"
    r"(?![A-Za-z0-9-]|\.[A-Za-z])"
    r"(?::\d{1,5})?"
    r"(?:[/?#][A-Za-z0-9\-._~:/?#\[\]@!$&()*+,;=%]*)?",
    re.IGNORECASE,
)
_ANY_URL_RE = re.compile(
    r"(?:(?:https?:)?//|www\.)[A-Za-z0-9\-._~:/?#\[\]@!$&()*+,;=%]+"
    r"|(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}(?::\d{1,5})?"
    r"(?:[/?#][A-Za-z0-9\-._~:/?#\[\]@!$&()*+,;=%]*)?",
    re.IGNORECASE,
)
_PATH_ID_RE = re.compile(
    r"/(?:share/)?(?:video|note|slides)/(\d{15,25})(?![0-9])",
    re.IGNORECASE,
)
_QUERY_ID_RE = re.compile(
    r"(?:^|[?&])(?:modal_id|aweme_id)=(\d{15,25})(?=$|[&#])",
    re.IGNORECASE,
)
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_BARE_ID_RE = re.compile(r"(?<![A-Za-z0-9])(\d{15,25})(?![A-Za-z0-9])")
_TRAILING_PUNCT = ".,;!?)]}"


class VideoNoteError(Exception):
    """可以直接展示给用户的校验错误。"""


def _valid_video_id(raw) -> bool:
    return isinstance(raw, str) and _VIDEO_ID_RE.fullmatch(raw) is not None


def _require_video_id(raw) -> str:
    if not _valid_video_id(raw):
        raise VideoNoteError("作品编号格式不正确")
    return raw


def normalize_note(raw) -> str:
    """校验备注并只整理首尾空白与换行符，正文中间原样保留。"""
    if not isinstance(raw, str):
        raise VideoNoteError("备注必须是文字")
    text = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        raise VideoNoteError("备注不能为空")
    if len(text) > MAX_NOTE_CHARS:
        raise VideoNoteError("备注最多 500 字")
    return text


def _clean_url_text(raw) -> str:
    if not isinstance(raw, str):
        return ""
    return raw.strip().rstrip(_TRAILING_PUNCT)


def _split_url(raw: str):
    """补默认协议后拆分；不是合法网址返回 None。"""
    text = _clean_url_text(raw)
    if not text:
        return None
    try:
        if text.startswith("//"):
            text = "https:" + text
        elif not _SCHEME_RE.match(text):
            text = "https://" + text
        p = urllib.parse.urlsplit(text)
        host = (p.hostname or "").strip().lower().rstrip(".")
    except Exception:
        return None
    if not host:
        return None
    return p, host


def _is_douyin_host(host: str) -> bool:
    return (
        host == "douyin.com"
        or host.endswith(".douyin.com")
        or host == "iesdouyin.com"
        or host.endswith(".iesdouyin.com")
    )


def _is_short_host(host: str) -> bool:
    return host in ("v.douyin.com", "jx.douyin.com")


def _ids_from_parts(parts) -> list[str]:
    p, host = parts
    if not _is_douyin_host(host) or _is_short_host(host):
        return []
    found: list[str] = []
    for m in _PATH_ID_RE.finditer(p.path or ""):
        found.append(m.group(1))
    for m in _QUERY_ID_RE.finditer(p.query or ""):
        found.append(m.group(1))
    return found


def _ids_from_url(raw) -> list[str]:
    try:
        parts = _split_url(raw)
        if parts is None:
            return []
        return _ids_from_parts(parts)
    except Exception:
        return []


def _canonical_short(parts) -> str:
    p, host = parts
    netloc = host
    if p.port:
        netloc = "%s:%s" % (host, p.port)
    return urllib.parse.urlunsplit(("https", netloc, p.path or "", p.query or "", p.fragment or ""))


def extract_id_from_url(url) -> str:
    """从抖音作品链接（含跟踪参数或夹在文字里）取作品编号；取不到返回空串。"""
    try:
        for vid in _ids_from_url(url):
            if _valid_video_id(vid):
                return vid
        if not isinstance(url, str):
            return ""
        for m in _URL_RE.finditer(url):
            for vid in _ids_from_url(m.group(0)):
                if _valid_video_id(vid):
                    return vid
    except Exception:
        return ""
    return ""


def parse_video_input(raw) -> dict:
    """解析备注框粘贴内容：纯编号、完整/分享链接或短链接。"""
    if not isinstance(raw, str):
        raise VideoNoteError("没认出抖音作品链接或作品编号")
    text = raw.strip()
    if not text:
        raise VideoNoteError("没认出抖音作品链接或作品编号")
    if _VIDEO_ID_RE.fullmatch(text):
        return {
            "kind": "id",
            "video_id": text,
            "url": "https://www.douyin.com/video/" + text,
        }

    ids: list[str] = []
    shorts: dict[str, str] = {}
    unknown_douyin = False
    for m in _URL_RE.finditer(text):
        candidate = _clean_url_text(m.group(0))
        parts = _split_url(candidate)
        if parts is None:
            continue
        _p, host = parts
        if not _is_douyin_host(host):
            continue
        if _is_short_host(host):
            canonical = _canonical_short(parts)
            shorts.setdefault(canonical.rstrip("/"), canonical)
            continue
        found = _ids_from_parts(parts)
        if found:
            for vid in found:
                if vid not in ids:
                    ids.append(vid)
        else:
            unknown_douyin = True

    # 普通网址（含非抖音链接）整段遮掉，避免把别的网址里的长数字当成作品编号。
    masked = _ANY_URL_RE.sub(" ", text)
    masked = _URL_RE.sub(" ", masked)
    for m in _BARE_ID_RE.finditer(masked):
        vid = m.group(1)
        if vid not in ids:
            ids.append(vid)

    if not ids and not shorts:
        raise VideoNoteError("没认出抖音作品链接或作品编号")
    if unknown_douyin or (shorts and (ids or len(shorts) > 1)) or len(ids) > 1:
        raise VideoNoteError("一次只能处理一条作品，请只粘贴一个作品链接或编号")
    if shorts:
        return {"kind": "short", "video_id": "", "url": next(iter(shorts.values()))}
    vid = ids[0]
    return {
        "kind": "id",
        "video_id": vid,
        "url": "https://www.douyin.com/video/" + vid,
    }


def _to_float(value) -> float:
    try:
        return float(value if value is not None else 0.0)
    except Exception:
        return 0.0


class VideoNoteStore:
    """一个 JSON 文件保存全部视频备注，写盘走同目录临时文件原子替换。"""

    def __init__(self, data_dir):
        self.data_dir = str(data_dir)
        os.makedirs(self.data_dir, exist_ok=True)
        self.path = os.path.join(self.data_dir, FILE_NAME)
        self._data = {"version": _VERSION, "notes": {}}
        self._load()

    # ---------------- 读写文件 ----------------

    def _load(self) -> None:
        if not os.path.isfile(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict) or not isinstance(data.get("notes"), dict):
                raise ValueError("结构不对")
            notes = {}
            for vid, rec in data["notes"].items():
                clean = self._clean_record(vid, rec)
                if clean is not None:
                    notes[vid] = clean
            self._data = {"version": _VERSION, "notes": notes}
        except Exception as e:
            # 文件坏了不能悄悄覆盖：先改名留底，再从空账开始。
            bad = self.path + ".corrupt-" + str(int(time.time()))
            try:
                os.replace(self.path, bad)
                _log.warning("[douyin] 视频备注文件损坏，已改名留底：%s（%s）", bad, e)
            except Exception:
                _log.warning("[douyin] 视频备注文件读取失败：%s", e)
            self._data = {"version": _VERSION, "notes": {}}

    @staticmethod
    def _clean_record(vid, rec):
        """单条坏记录返回 None（跳过）；正常记录整理成固定字段。"""
        if not _valid_video_id(vid) or not isinstance(rec, dict):
            return None
        try:
            note = normalize_note(rec.get("note"))
        except Exception:
            return None
        title = rec.get("title")
        author = rec.get("author")
        return {
            "video_id": vid,
            "note": note,
            "title": title if isinstance(title, str) else ("" if title is None else str(title)),
            "author": author if isinstance(author, str) else ("" if author is None else str(author)),
            "created_at": _to_float(rec.get("created_at")),
            "updated_at": _to_float(rec.get("updated_at")),
        }

    def _save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(self._data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    # ---------------- 备注读写 ----------------

    def save_note(self, video_id, note, now=None) -> dict:
        vid = _require_video_id(video_id)
        text = normalize_note(note)
        ts = _to_float(time.time() if now is None else now)
        notes = self._data.setdefault("notes", {})
        old = notes.get(vid)
        if isinstance(old, dict):
            rec = {
                "video_id": vid,
                "note": text,
                "title": str(old.get("title") or ""),
                "author": str(old.get("author") or ""),
                "created_at": _to_float(old.get("created_at")),
                "updated_at": ts,
            }
        else:
            rec = {
                "video_id": vid,
                "note": text,
                "title": "",
                "author": "",
                "created_at": ts,
                "updated_at": ts,
            }
        notes[vid] = rec
        self._save()
        return copy.deepcopy(rec)

    def get_note(self, video_id):
        vid = _require_video_id(video_id)
        rec = self._data.setdefault("notes", {}).get(vid)
        return copy.deepcopy(rec) if isinstance(rec, dict) else None

    def list_notes(self) -> list[dict]:
        notes = self._data.setdefault("notes", {})
        items = [r for r in notes.values() if isinstance(r, dict)]
        items.sort(
            key=lambda r: (
                -_to_float(r.get("updated_at")),
                -_to_float(r.get("created_at")),
                str(r.get("video_id") or ""),
            )
        )
        return [copy.deepcopy(r) for r in items]

    def delete_note(self, video_id) -> bool:
        vid = _require_video_id(video_id)
        notes = self._data.setdefault("notes", {})
        if vid not in notes:
            return False
        notes.pop(vid, None)
        self._save()
        return True

    def update_meta(self, video_id, title="", author="") -> dict | None:
        """只给已有备注被动补标题/作者；未收录不创建记录，也不改修改时间。"""
        vid = _require_video_id(video_id)
        notes = self._data.setdefault("notes", {})
        rec = notes.get(vid)
        if not isinstance(rec, dict):
            return None
        new_title = title.strip() if isinstance(title, str) else ""
        new_author = author.strip() if isinstance(author, str) else ""
        changed = False
        if new_title and new_title != rec.get("title"):
            rec["title"] = new_title
            changed = True
        if new_author and new_author != rec.get("author"):
            rec["author"] = new_author
            changed = True
        if changed:
            self._save()
        return copy.deepcopy(rec)


def prompt_text(store, video_id) -> str:
    """取已保存备注正文；没备注/空备注返回空串，不返回标题或作者。"""
    if store is None:
        return ""
    try:
        entry = store.get_note(video_id)
    except VideoNoteError:
        return ""
    if not isinstance(entry, dict):
        return ""
    note = entry.get("note")
    return note if isinstance(note, str) and note.strip() else ""
