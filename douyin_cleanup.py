"""抖音历史清理（每天一次）：压缩材料、去掉图片路径。

从 astrbot_plugin_think_cleaner 移植的抖音相关部分
（本地补丁(dycleanup_20261204)）：
- 自主观看材料压成「标题 + 一句概括 + 热评」——台词删掉、画面概括掉；
- 转来的视频压成「分享信息 + 标题 + 热评」；
- 历史里的 <image_caption>…</image_caption> 与 [Image N: original path …]
  换成占位符（默认 [图片]）。

不做 think 清理、不做定时任务压缩——那些属于 astrbot_plugin_think_cleaner。

安全设计（照搬原插件）：
- 只动本插件相关会话（douyin umo + 已合并的 QQ umo）；
- 任意一个目标会话有在途请求、或最近有更新，就整轮放弃（当天不执行）；
- 调度默认 04:30（配置 cleanup_run_at），可在配置文件里改；
- dry_run 开关（默认 false，真执行）。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import datetime, timedelta

# 安全审查要求（2026-12-04）：logger 必须且只能从 astrbot.api 导入，
# 不再用 try/except 回退到 Python 内置 logging。
from astrbot.api import logger

THINK_TYPE = "think"

MATERIAL_MARKS = ("【自主观看·插件注入】", "【自主观看·插件注入·已压缩】", "（你刚刷到一条抖音")
FWD_MARKS = (
    "［视频］", "[视频]", "［视频·已压缩］", "[视频·已压缩]",
    "［图文］", "[图文]", "［图文·已压缩］", "[图文·已压缩]",
    # 本地补丁(fmtalign_20261204)：转发卡片头统一成【收到转发】（视频/图文不分）
    "【收到转发】", "【收到转发·已压缩】",
)
_FWD_SUBSTRINGS = ("他转来一条视频", "他转来一篇图文作品", "他转来一条抖音")


def _message_text(msg):
    c = msg.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        for p in c:
            if isinstance(p, dict) and p.get("type") == "text":
                return str(p.get("text") or "")
    return ""


def _replace_message_text(msg, text):
    c = msg.get("content")
    if isinstance(c, str):
        new = dict(msg)
        new["content"] = text
        return new
    if isinstance(c, list):
        parts = []
        replaced = False
        for p in c:
            if (not replaced) and isinstance(p, dict) and p.get("type") == "text":
                parts.append({"type": "text", "text": text})
                replaced = True
            else:
                parts.append(p)
        new = dict(msg)
        new["content"] = parts
        return new
    new = dict(msg)
    new["content"] = text
    return new


def _is_material(msg):
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return False
    text = _message_text(msg)
    return bool(text) and text.startswith(MATERIAL_MARKS)


def _is_forwarded_video(msg):
    """转发的视频/图文卡片（本地补丁(fmtalign_20261204)：新头也认）。"""
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return False
    text = _message_text(msg)
    if not text:
        return False
    if text.startswith(FWD_MARKS):
        return True
    head = text[:80]
    return any(s in head for s in _FWD_SUBSTRINGS)


_SAID_RE = re.compile(r"（他刚才还说了：(.*?)，一并回应，别拆成两条。）", re.S)


def _parse_said(text) -> str:
    """清理时要保住他自己说的话（合并进材料的那句），压缩时单独留一行。"""
    m = _SAID_RE.search(str(text or ""))
    return m.group(1).strip()[:120] if m else ""


def _parse_forwarded(text, summary: str = ""):
    """你转来的视频/图文：保留 头 + 标题 + 概况 + 热评。

    本地补丁(fmtalign_20261204)：热评同时认平铺（热评：xxx）和编号
    （热评：\n 1. xxx）两种格式；压缩头统一成【收到转发·已压缩】。
    本地补丁(cardsum_20261204)：卡片也走概括——summary 非空时插"概况："行。
    """
    said = _parse_said(text)
    lines = [x.rstrip() for x in str(text).splitlines()]
    head = ""
    title = ""
    hot = []
    in_hot = False
    for raw in lines:
        s = raw.strip()
        if not s:
            in_hot = False
            continue
        if not head and (
            s.startswith(FWD_MARKS)
            or any(sub in s[:80] for sub in _FWD_SUBSTRINGS)
        ):
            head = s
            continue
        if s.startswith("标题："):
            title = s
            in_hot = False
            continue
        if s.startswith("热评："):
            if len(s) > len("热评："):
                hot.append(s[len("热评："):].strip())  # 旧平铺格式：内容跟在标签后
            in_hot = True
            continue
        if in_hot:
            m = re.match(r"^\d+\.\s*(.+)$", s)
            if m:
                hot.append(m.group(1).strip())
                continue
            in_hot = False
    head = "【收到转发·已压缩】（他转来一条抖音）"
    out = [head]
    if title:
        out.append(title)
    if summary:
        out.append("概况：" + summary)
    if said:
        out.append("他说：" + said)
    out.extend("热评：" + h for h in hot[:3])
    return "\n".join(out)


def _parse_material(text):
    """从材料里抽标题和热评。"""
    title = ""
    hot = []
    in_hot = False
    for raw in str(text).splitlines():
        s = raw.strip()
        if s.startswith("标题："):
            title = s[len("标题："):].strip()
            in_hot = False
            continue
        if s.startswith("热评："):
            in_hot = True
            continue
        if in_hot:
            if not s:
                in_hot = False
                continue
            m = re.match(r"^\d+\.\s*(.+)$", s)
            if m:
                hot.append(m.group(1).strip())
                continue
            break
    return title, hot


def _material_sections(text):
    """从材料里抽 标题 / 画面 / 台词 / 热评。"""
    title = ""
    visual = ""
    speech = ""
    hot = []
    mode = None
    for raw in str(text).splitlines():
        s = raw.strip()
        if s.startswith("标题："):
            title = s[len("标题："):].strip()
            mode = None
            continue
        if s.startswith("【画面】"):
            mode = "visual"
            visual = s[len("【画面】"):].strip()
            continue
        if s.startswith("【台词】"):
            mode = "speech"
            speech = s[len("【台词】"):].strip()
            continue
        # 本地补丁(fmtalign_20261204)：新格式（③）的画面/台词改挂在
        # "视频内容：" / "音频的文字：" 行下；look 模式的"（这轮不转述…）"
        # 不是内容，跳过（概括自然为空，压成标题+热评）。
        if s.startswith("视频内容："):
            body = s[len("视频内容："):].strip()
            if body.startswith("（这轮不转述") or body.startswith("（没拿到"):
                mode = None
                continue
            mode = "visual"
            visual = body
            continue
        if s.startswith("音频的文字："):
            mode = "speech"
            speech = s[len("音频的文字："):].strip()
            continue
        if s.startswith("热评："):
            mode = "hot"
            continue
        if s.startswith("（看完自己决定") or s.startswith("（这是你刚转出去"):
            break
        if mode == "visual":
            visual += "\n" + s
        elif mode == "speech":
            speech += "\n" + s
        elif mode == "hot":
            m = re.match(r"^\d+\.\s*(.+)$", s)
            if m:
                hot.append(m.group(1).strip())
    return title, visual.strip(), speech.strip(), hot


SUMMARY_SYSTEM_PROMPT = (
    "你是一个视频内容概括器。只输出一句话，不要解释、不要前缀、不要加引号。"
)


async def _summarize_material(provider, text, max_chars=40, timeout=30):
    """让模型把材料里的画面+台词概括成一句话。失败返回空串。"""
    if provider is None:
        return ""
    title, visual, speech, _hot = _material_sections(text)
    if not (visual or speech):
        return ""
    body = []
    if title:
        body.append("标题：" + title[:120])
    if visual:
        body.append("画面：" + visual[:1200])
    if speech:
        body.append("台词：" + speech[:400])
    prompt = "\n".join(body) + (
        "\n\n请用不超过 %d 个字概括这段视频讲了什么、表达了什么。"
        "只描述内容本身，不要评价，不要复述标题，不要以“视频中”“该视频”开头。" % max_chars
    )
    try:
        resp = await asyncio.wait_for(
            provider.text_chat(
                prompt=prompt,
                system_prompt=SUMMARY_SYSTEM_PROMPT,
                request_max_retries=1,
            ),
            timeout=timeout,
        )
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        logger.warning("[douyin-cleanup] 材料概括失败：%s", e)
        return ""
    out = (getattr(resp, "completion_text", "") or "").strip()
    if not out:
        return ""
    out = out.splitlines()[0].strip().strip("\u201c\u201d\"'\u300c\u300d")
    if len(out) > max_chars * 2:
        out = out[: max_chars * 2]
    return out


async def _compress_materials(
    history,
    keep_full,
    provider=None,
    summarize=True,
    max_chars=40,
    keep_hot=2,
    max_summaries=0,
    timeout=30,
    budget=0,
):
    """把较早的自主观看材料压成「一句概括 + 热评」，转来的卡片压成「标题 + 概况 + 热评」。

    本地补丁(cardsum_20261204)：转发卡片同样走概括（预算/上限与材料共享）。
    返回 (压缩条数, 新历史, 概括条数)。
    """
    idxs = [
        i for i, m in enumerate(history) if _is_material(m) or _is_forwarded_video(m)
    ]
    if len(idxs) <= keep_full:
        return 0, history, 0
    targets = idxs[:-keep_full] if keep_full > 0 else idxs
    out = list(history)
    changed = 0
    summarized = 0
    deadline = time.monotonic() + budget if budget and budget > 0 else None
    for i in targets:
        m = out[i]
        text = _message_text(m)
        if _is_forwarded_video(m):
            if text.startswith((
                "［视频·已压缩］", "[视频·已压缩]",
                "［图文·已压缩］", "[图文·已压缩]",
                "【收到转发·已压缩】",
            )):
                continue
            # 本地补丁(cardsum_20261204)：卡片也走概括（look 模式的卡片没有
            # 画面/台词内容，概括自然为空）。计入同一个 summarized 计数和预算。
            summary = ""
            if summarize and provider is not None:
                within_limit = max_summaries <= 0 or summarized < max_summaries
                within_budget = deadline is None or time.monotonic() < deadline
                if within_limit and within_budget:
                    summary = await _summarize_material(
                        provider, text, max_chars=max_chars, timeout=timeout
                    )
                    if summary:
                        summarized += 1
            out[i] = _replace_message_text(m, _parse_forwarded(text, summary=summary))
            changed += 1
            continue
        if text.startswith("【自主观看·插件注入·已压缩】"):
            continue
        title, hot = _parse_material(text)
        said = _parse_said(text)
        summary = ""
        if summarize and provider is not None:
            within_limit = max_summaries <= 0 or summarized < max_summaries
            within_budget = deadline is None or time.monotonic() < deadline
            if within_limit and within_budget:
                summary = await _summarize_material(
                    provider, text, max_chars=max_chars, timeout=timeout
                )
                if summary:
                    summarized += 1
        new_text = "【自主观看·插件注入·已压缩】标题：" + (title or "（无标题）")
        if summary:
            new_text += "\n概况：" + summary
        if said:
            new_text += "\n他说：" + said
        if summary:
            if keep_hot > 0 and hot:
                new_text += "\n热评："
                for n, h in enumerate(hot[:keep_hot], 1):
                    new_text += "\n%d. %s" % (n, h)
        elif hot:
            new_text += "\n热评："
            for n, h in enumerate(hot[:3], 1):
                new_text += "\n%d. %s" % (n, h)
        out[i] = _replace_message_text(m, new_text)
        changed += 1
    return changed, out, summarized


def _parse_history(raw):
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _as_epoch(value):
    """把 updated_at（可能是 datetime / 字符串 / 数字）转成 epoch 秒。"""
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        return value.timestamp()
    text = str(value).strip()
    if not text:
        return 0.0
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text[: len(fmt) + 6], fmt).timestamp()
        except Exception:
            continue
    try:
        return datetime.fromisoformat(text).timestamp()
    except Exception:
        return 0.0


IMAGE_CAPTION_RE = re.compile(r"<image_caption>[\s\S]*?</image_caption>", re.I)
IMAGE_PATH_RE = re.compile(r"\[Image (?:Attachment|\d+):[\s\S]*?original path[^\]]*\]", re.I)
# 本地补丁(sysnotice_20261209)：AstrBot 把动图转 3×3 拼图时插的 <system_notice>，一律清掉
SYSTEM_NOTICE_RE = re.compile(r"<system_notice>[\s\S]*?</system_notice>", re.I)


def _strip_image_marks(history, placeholder="[图片]"):
    """把历史里的 <image_caption>…</image_caption> 和
    [Image N: original path …] / [Image Attachment: …] 换成占位符。

    返回 (改动条数, 新历史列表)。
    """
    placeholder = str(placeholder or "[图片]")
    changed = 0

    for idx, msg in enumerate(history):
        if not isinstance(msg, dict):
            continue
        # 只清用户消息：这些标记只出现在对方发来的内容里，
        # 她自己的回复可能会引用这串字样讨论它，不能动。
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            new_text, n = IMAGE_CAPTION_RE.subn("", content)
            new_text, n2 = IMAGE_PATH_RE.subn("", new_text)
            new_text, n3 = SYSTEM_NOTICE_RE.subn("", new_text)
            if n or n2 or n3:
                new_text = new_text.strip()
                history[idx] = dict(msg, content=new_text or placeholder)
                changed += 1
            continue
        if not isinstance(content, list):
            continue

        parts = []
        has_placeholder = False
        touched = False
        for p in content:
            if not (isinstance(p, dict) and p.get("type") == "text"):
                parts.append(p)
                continue
            text = str(p.get("text") or "")
            new_text, n1 = IMAGE_CAPTION_RE.subn("", text)
            new_text, n2 = IMAGE_PATH_RE.subn("", new_text)
            new_text, n3 = SYSTEM_NOTICE_RE.subn("", new_text)
            if not (n1 or n2 or n3):
                parts.append(p)
                continue
            touched = True
            rest = new_text.strip()
            if rest:
                parts.append({"type": "text", "text": rest})
            elif not has_placeholder:
                parts.append({"type": "text", "text": placeholder})
                has_placeholder = True

        if touched:
            history[idx] = dict(msg, content=parts or [{"type": "text", "text": placeholder}])
            changed += 1

    return changed, history


class DouyinCleanup:
    """每天定时清一次本插件相关会话里的抖音材料与图片路径。"""

    def __init__(self, owner):
        self.owner = owner
        self._task = None

    # ---------- 配置 ----------
    def _c(self, key, default=None):
        try:
            return self.owner.cfg(key)
        except Exception:
            return default

    # ---------- 生命周期 ----------
    def start(self) -> None:
        if not bool(self._c("cleanup_enabled", True)):
            logger.info("[douyin-cleanup] 未启用")
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="douyin_cleanup_loop")
        logger.info(
            "[douyin-cleanup] 已启动：每天 %s 清理抖音材料与图片路径（保留最近 %s 条材料，dry_run=%s）",
            self._c("cleanup_run_at", "04:30"),
            self._c("cleanup_keep_materials", 3),
            bool(self._c("cleanup_dry_run", False)),
        )

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    # ---------- 调度 ----------
    async def _loop(self):
        while True:
            wait = self._seconds_until_run()
            logger.info("[douyin-cleanup] 下次执行：约 %d 秒后", int(wait))
            await asyncio.sleep(wait)
            try:
                ok = await self._run_once()
                if not ok:
                    # 本地补丁(cleanupretry_20261209)：被拦就隔一小时再试一次
                    retry_min = max(1, int(self._c("cleanup_retry_after_minutes", 60) or 60))
                    logger.warning(
                        "[douyin-cleanup] 本轮被拦，%d 分钟后再试一次", retry_min
                    )
                    await asyncio.sleep(retry_min * 60)
                    if not await self._run_once():
                        logger.warning("[douyin-cleanup] 重试仍被拦，等下一次定时")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.error("[douyin-cleanup] 执行出错：%s", e, exc_info=True)
            # 防止同一分钟内重复触发
            await asyncio.sleep(90)

    def _seconds_until_run(self):
        raw = str(self._c("cleanup_run_at") or "04:30")
        try:
            hh, mm = [int(x) for x in raw.split(":")[:2]]
        except Exception:
            hh, mm = 4, 30
        now = datetime.now()
        target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return max(30.0, (target - now).total_seconds())

    # ---------- 冲突检测 ----------
    def _has_active_event(self, umo: str) -> bool:
        try:
            from astrbot.core.utils.active_event_registry import active_event_registry

            events = getattr(active_event_registry, "_events", {}) or {}
            return bool(events.get(umo))
        except Exception:
            return False

    # ---------- 目标会话 ----------
    def _target_umos(self) -> list:
        umos = []
        shared = getattr(self.owner, "shared", None)
        if shared is not None:
            try:
                umos.extend(shared.umos())
            except Exception:
                pass
        try:
            u = self.owner._douyin_umo()
            if u and u not in umos:
                umos.append(u)
        except Exception:
            pass
        return [str(u) for u in umos if u]

    # ---------- 主流程 ----------
    async def _run_once(self):
        cm = getattr(self.owner.context, "conversation_manager", None)
        if cm is None:
            logger.warning("[douyin-cleanup] 拿不到 conversation_manager，跳过")
            return False

        dry_run = bool(self._c("cleanup_dry_run", False))
        keep_materials = max(0, int(self._c("cleanup_keep_materials", 3) or 0))
        summarize_materials = bool(self._c("cleanup_summarize", True))
        summary_max_chars = max(10, int(self._c("cleanup_summary_max_chars", 40) or 40))
        summary_keep_hot = max(0, int(self._c("cleanup_summary_keep_hot", 2) or 0))
        max_summaries = max(0, int(self._c("cleanup_max_summaries", 15) or 0))
        summary_timeout = max(5, int(self._c("cleanup_summary_timeout", 30) or 30))
        summary_budget = max(0, int(self._c("cleanup_summary_budget", 300) or 0))
        skip_minutes = int(self._c("cleanup_skip_minutes", 10) or 0)
        strip_images = True
        image_placeholder = str(self._c("cleanup_image_placeholder", "[图片]") or "[图片]")

        provider = None
        if summarize_materials:
            try:
                provider = await self.owner.context.get_using_provider_async()
            except Exception as e:  # noqa: BLE001
                logger.warning("[douyin-cleanup] 拿不到模型，材料只压标题+热评：%s", e)
                provider = None
            if provider is None:
                logger.warning("[douyin-cleanup] 没有可用模型，材料只压标题+热评")

        try:
            convs = await cm.get_conversations()
        except Exception as e:  # noqa: BLE001
            logger.warning("[douyin-cleanup] 读取会话列表失败：%s", e)
            return False

        want = set(self._target_umos())
        targets = []
        for conv in convs:
            umo = str(getattr(conv, "user_id", "") or "")
            if umo in want:
                targets.append((umo, conv))

        if not targets:
            return True

        logger.info(
            "[douyin-cleanup] 开始：相关会话 %d 个（dry_run=%s，保留最近 %d 条材料）",
            len(targets),
            dry_run,
            keep_materials,
        )

        # 先做整体冲突检测：任意一个目标会话有在途/刚更新，就整轮放弃
        now = time.time()
        for umo, conv in targets:
            if self._has_active_event(umo):
                logger.warning("[douyin-cleanup] %s 有在途请求，今天不执行", umo)
                return False
            if skip_minutes:
                ts = _as_epoch(getattr(conv, "updated_at", None))
                if ts and now - ts < skip_minutes * 60:
                    logger.warning(
                        "[douyin-cleanup] %s 最近 %d 分钟有更新，今天不执行",
                        umo,
                        skip_minutes,
                    )
                    return False

        total_compressed = 0
        total_images = 0
        total_summarized = 0
        changed = 0
        for umo, conv in targets:
            cid = str(
                getattr(conv, "cid", "") or getattr(conv, "conversation_id", "") or ""
            )
            raw = getattr(conv, "history", "")
            # 本地补丁(expectedrev_20261223)：记下这份历史读入时的修订凭证，写回必须仍是它。
            revision = getattr(conv, "revision", None)
            history = _parse_history(raw)
            if not history:
                continue
            images = 0
            new_history = history
            if strip_images:
                images, new_history = _strip_image_marks(new_history, image_placeholder)
            compressed = 0
            summarized = 0
            compressed, new_history, summarized = await _compress_materials(
                new_history,
                keep_materials,
                provider=provider,
                summarize=summarize_materials,
                max_chars=summary_max_chars,
                keep_hot=summary_keep_hot,
                max_summaries=max_summaries,
                timeout=summary_timeout,
                budget=summary_budget,
            )
            total_summarized += summarized
            if compressed <= 0 and images <= 0:
                continue
            total_compressed += compressed
            total_images += images
            changed += 1
            old_size = len(raw) if isinstance(raw, str) else len(json.dumps(history, ensure_ascii=False))
            new_size = len(json.dumps(new_history, ensure_ascii=False))
            logger.info(
                "[douyin-cleanup] %s：压 %d 条抖音材料（其中概括 %d 条）、清 %d 条图片标记，%d → %d 字节",
                umo,
                compressed,
                summarized,
                images,
                old_size,
                new_size,
            )
            if dry_run or not cid:
                continue
            if revision is None:
                logger.warning(
                    "[douyin-cleanup] %s 没有历史版本凭证，放弃写回，避免覆盖清理期间的新消息",
                    umo,
                )
                continue
            try:
                await cm.update_conversation(
                    umo, cid, history=new_history, expected_revision=revision
                )
            except Exception as e:  # noqa: BLE001
                if type(e).__name__ == "ConversationConflictError":
                    logger.warning(
                        "[douyin-cleanup] %s 清理期间历史有更新，已放弃写回旧副本，下次再清理",
                        umo,
                    )
                elif isinstance(e, TypeError) and "expected_revision" in str(e):
                    logger.warning(
                        "[douyin-cleanup] %s 当前核心不支持带版本核对，已拒绝写回旧副本",
                        umo,
                    )
                else:
                    logger.warning("[douyin-cleanup] 写回 %s 失败：%s", umo, e)

        logger.info(
            "[douyin-cleanup] 完成：%d 个会话，压 %d 条抖音材料（其中概括 %d 条）、清 %d 条图片标记%s",
            changed,
            total_compressed,
            total_summarized,
            total_images,
            "（dry_run，未写库）" if dry_run else "",
        )
        return True
