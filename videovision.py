"""让视觉模型看视频：抽帧拼图后交给 opencode 的视觉模型转述。

当前做法：视频切成若干 60 秒片段，抽帧拼成 3×3 网格图，逐段交给视觉模型，
最后按顺序拼接描述。

本地补丁(ocvision_20261202)：首选 opencode_go/glm-5.3-flash，
兜底 opencode_go/deepseek-v4.1-flash；key 统一从 AstrBot 的 provider_sources 取。
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.dirname(os.path.dirname(HERE))  # .../core/data
# 本地补丁(pluginname_20261206)：插件名按安装目录名取，不写死——
# 打包版目录叫 astrbot_douyin_unschizophrenia，写死会读错配置、写错数据目录。
PLUGIN_NAME = os.path.basename(HERE)
PLUGIN_CFG_NAME = PLUGIN_NAME + "_config.json"
TOOLS = os.path.join(DATA, "tools")
BILI_CFG = os.path.join(
    DATA, "config", "astrbot_plugin_bilibili_ai_bot_config.json"
)
# 本地副本优先：这样删掉 B 站插件也不影响这里的看视频能力
LOCAL_VISION_CFG = os.path.join(HERE, "vision_config.json")
# 调试日志写到插件数据目录（不污染插件安装目录）
_VLOG_DIR = os.path.join(DATA, "plugin_data", PLUGIN_NAME)

# 本地补丁(visiongate_20261203)：转述首要/兜底模型全部来自面板配置，
# 不再有任何写死的内置默认（原 PRIMARY_/FALLBACK_/DEFAULT_ 常量已退役）。
# opencode 网关走 Cloudflare，Python 默认 UA 会被 1010 拦；统一用浏览器 UA
_HTTP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
MAX_CLIP_BYTES = 18 * 1024 * 1024
# 抽帧时直接缩到这个尺寸（拼图每一格的大小）：单帧原尺寸太大，30 张就是千万像素级
FRAME_W, FRAME_H = 640, 360
# 3×3 拼图：9 帧拼一张，整张 1920×1080
SHEET_COLS, SHEET_ROWS = 3, 3


def _ssl_ctx():
    """统一的 HTTPS 上下文：装了 certifi 就用它的证书链。"""
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _vision_candidates() -> list:
    """按可靠性排出配置文件的候选路径，不依赖单一路径推算。"""
    out = [LOCAL_VISION_CFG, BILI_CFG]
    # 从本文件往上找：任何 <祖先>/config/astrbot_plugin_bilibili_ai_bot_config.json
    cur = HERE
    for _ in range(6):
        cur = os.path.dirname(cur)
        if not cur or cur == os.path.dirname(cur):
            break
        out.append(os.path.join(cur, "config", "astrbot_plugin_bilibili_ai_bot_config.json"))
    seen, uniq = set(), []
    for p in out:
        if p and p not in seen:
            seen.add(p)
            uniq.append(p)
    return uniq


def _provider_from_astrbot(source_id: str, host_hint: str = "") -> dict:
    """从 AstrBot 自己的 cmd_config.json 里取指定供应商的 key/base，作为最后一层兜底。"""
    path = os.path.join(DATA, "cmd_config.json")
    try:
        with open(path, encoding="utf-8-sig") as f:
            d = json.load(f)
    except Exception as e:
        _vision_debug("读 cmd_config 失败: %s" % e)
        return {}
    for s in d.get("provider_sources") or []:
        sid = str(s.get("id") or "")
        base = str(s.get("api_base") or "")
        if sid != source_id and (not host_hint or host_hint not in base.lower()):
            continue
        k = s.get("key")
        key = ""
        if isinstance(k, list) and k:
            key = str(k[0]).strip()
        elif isinstance(k, str):
            key = k.strip()
        if key:
            return {"key": key, "base": base.rstrip("/")}
    return {}


def _plugin_model_cfg(key: str) -> dict:
    """从插件面板读「供应商ID/模型名」并解析出 model/base/key；没配或供应商没 key 返回 {}。

    本地补丁(visionpanel_20261203)：转述的首要/兜底模型进面板可配（⑧ 平台两项）。
    供应商必须在 AstrBot 的 provider_sources 里配了 key；base/key 都从那里取，key 不进面板。
    """
    try:
        path = os.path.join(
            DATA, "config", PLUGIN_CFG_NAME
        )
        with open(path, encoding="utf-8-sig") as f:
            conf = json.load(f)
    except Exception as e:
        _vision_debug("读插件配置失败: %s" % e)
        return {}
    raw = str(conf.get(key) or "").strip().replace("／", "/")
    if not raw:
        return {}
    if "/" not in raw:
        # 本地补丁(visiongate_20261203)：裸模型名不再默认任何供应商——
        # key 无处解析，直接当没配，提示写清格式。
        _vision_debug("面板 %s=%s：缺供应商ID/（应为 供应商ID/模型名），忽略" % (key, raw))
        return {}
    source, _, bare = raw.partition("/")
    source = source.strip()
    bare = bare.strip().lower()
    fb = _provider_from_astrbot(source)
    if not fb.get("key"):
        _vision_debug("面板 %s=%s：供应商 %s 没配 key，忽略" % (key, raw, source))
        return {}
    return {
        "model": bare,
        "base": (fb.get("base") or "").rstrip("/"),
        "key": fb["key"],
    }


def _vision_debug(msg: str) -> None:
    """把取配置的过程记一行，出问题时能直接看是哪一步没拿到。"""
    try:
        line = "%s %s\n" % (time.strftime("%m-%d %H:%M:%S"), msg)
        os.makedirs(_VLOG_DIR, exist_ok=True)
        with open(os.path.join(_VLOG_DIR, "vision_debug.log"), "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


def _bare_model(name: str) -> str:
    """去掉“供应商/”前缀并小写：接口只认裸模型名。"""
    m = str(name or "").strip()
    if "/" in m:
        m = m.split("/", 1)[1]
    return m.lower()


def _vision_cfg() -> dict:
    """转述模型配置：面板 ⑧「转述首要模型」是唯一来源。

    本地补丁(visiongate_20261203)：留空 = 没有转述（describe 自动按 look 处理），
    不再有写死的内置默认、不读 vision_config.json。
    """
    pm = _plugin_model_cfg("vision_primary_model")
    if not pm:
        _vision_debug("未配置转述首要模型（面板 ⑧），describe 将按 look 处理")
        return {"model": "", "base": "", "key": "", "fps": 1}
    fps = 1
    try:
        with open(LOCAL_VISION_CFG, encoding="utf-8-sig") as f:
            fps = max(1, int(json.load(f).get("VIDEO_VISION_FPS") or 1))
    except Exception:
        pass
    pm["fps"] = fps
    _vision_debug(
        "首要模型来自面板：%s @ %s（key长度 %d）"
        % (pm["model"], pm["base"], len(pm["key"]))
    )
    return pm

def _fallback_cfg() -> dict:
    """兜底视觉模型：面板 ⑧「转述兜底模型」。

    本地补丁(visiongate_20261203)：留空 = 没有兜底——首要失败这段就没看成，
    不再有任何写死的替补。
    """
    fm = _plugin_model_cfg("vision_fallback_model")
    if fm:
        fm["max_tokens"] = 2000
        _vision_debug(
            "兜底模型来自面板：%s @ %s（key长度 %d）"
            % (fm["model"], fm["base"], len(fm["key"]))
        )
        return fm
    _vision_debug("未配置转述兜底模型（面板 ⑧），首要失败不再重试")
    return {}


def _describe_ready() -> bool:
    """转述能力检查：配了首要转述模型（key 解析得到）才算有。"""
    try:
        return bool(_vision_cfg().get("key"))
    except Exception:
        return False


def _tools():
    if TOOLS not in sys.path:
        sys.path.insert(0, TOOLS)
    import video_watch

    return video_watch


# ---------------- ffmpeg 自给自足（本地补丁(ffauto_20261203)） ----------------

FF_DIR = os.path.join(DATA, "plugin_data", PLUGIN_NAME, "ffmpeg")
_FF_CACHE = {"path": "", "checked": 0.0}


def _cfg_str(key: str) -> str:
    """读插件面板配置里的字符串项（BOM 兼容）。"""
    import json as _json

    try:
        with open(
            os.path.join(DATA, "config", PLUGIN_CFG_NAME),
            encoding="utf-8-sig",
        ) as f:
            return str((_json.load(f) or {}).get(key) or "").strip()
    except Exception:
        return ""


def _ffmpeg_candidates() -> list:
    """按优先级找 ffmpeg：面板 → 插件数据目录（自动下载目标）→ PATH → 老的 tools 目录。"""
    out = []
    cfg = _cfg_str("ffmpeg_binary")
    if cfg:
        out.append(cfg)
        out.append(os.path.join(cfg, "ffmpeg.exe"))
    out.append(os.path.join(FF_DIR, "ffmpeg.exe"))
    out.append(os.path.join(FF_DIR, "bin", "ffmpeg.exe"))
    try:
        import shutil as _sh

        w = _sh.which("ffmpeg")
        if w:
            out.append(w)
    except Exception:
        pass
    try:
        out.append(_tools().FFMPEG)  # 老机器兜底：data/tools 里有就用
    except Exception:
        pass
    seen, uniq = set(), []
    for p in out:
        if p and p not in seen:
            seen.add(p)
            uniq.append(p)
    return uniq


def _ffmpeg_path() -> str:
    """拿到可用的 ffmpeg；一个都没有就自动下载一份到插件数据目录（一次性）。"""
    import time as _t

    now = _t.time()
    if _FF_CACHE["path"] and _FF_CACHE["checked"] > now - 300:
        return _FF_CACHE["path"]
    for p in _ffmpeg_candidates():
        if p and os.path.isfile(p):
            _FF_CACHE.update(path=p, checked=now)
            return p
    path = _download_ffmpeg()
    _FF_CACHE.update(path=path, checked=now)
    return path


def _download_ffmpeg() -> str:
    """下载 ffmpeg 构建到 FF_DIR，抽出 ffmpeg.exe/ffprobe.exe（标记防重复）。"""
    import io as _io
    import urllib.request
    import zipfile

    os.makedirs(FF_DIR, exist_ok=True)
    done_marker = os.path.join(FF_DIR, ".done")
    exe = os.path.join(FF_DIR, "ffmpeg.exe")
    alt = os.path.join(FF_DIR, "bin", "ffmpeg.exe")
    if os.path.isfile(exe) or os.path.isfile(alt):
        with open(done_marker, "w", encoding="utf-8") as f:
            f.write("ok\n")
        return exe if os.path.isfile(exe) else alt
    if os.path.isfile(done_marker):
        return ""
    urls = [
        "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
        "https://github.com/BtbN/FFmpeg-Builds/releases/latest/download/ffmpeg-master-latest-win64-gpl.zip",
    ]
    for u in urls:
        _vision_debug("开始下载 ffmpeg：%s" % u)
        try:
            req = urllib.request.Request(u, headers={"User-Agent": _HTTP_UA})
            with urllib.request.urlopen(req, timeout=3600, context=_ssl_ctx()) as r:
                blob = r.read()
            zf = zipfile.ZipFile(_io.BytesIO(blob))
            for name in zf.namelist():
                base = os.path.basename(name)
                if base in ("ffmpeg.exe", "ffprobe.exe"):
                    with zf.open(name) as src, open(os.path.join(FF_DIR, base), "wb") as dst:
                        dst.write(src.read())
            if os.path.isfile(exe):
                with open(done_marker, "w", encoding="utf-8") as f:
                    f.write(u + "\n")
                _vision_debug("ffmpeg 下载完成：%s" % exe)
                return exe
        except Exception as e:
            _vision_debug("ffmpeg 下载失败（%s）：%s" % (u, e))
    return ""


def _probe_duration_ff(path: str) -> float:
    """用 ffmpeg 的 stderr 读时长（video_watch 同款思路，免 ffprobe）。"""
    import re as _re

    try:
        r = subprocess.run(
            [_ffmpeg_path(), "-i", path, "-hide_banner"],
            capture_output=True, timeout=60, text=True,
            encoding="utf-8", errors="replace",
        )
        m = _re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr or "")
        if m:
            return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    except Exception:
        pass
    return 0.0


def _vw_safe():
    """video_watch（data/tools）可选：没有也不崩，调用方各自降级。"""
    try:
        return _tools()
    except Exception:
        return None


# ---------------- 音频转写自给自足（本地补丁(stt_20261203)） ----------------




def _bridge_base() -> str:
    """桥地址：读插件配置，读不到用默认值。"""
    import json as _json

    path = os.path.join(DATA, "config", PLUGIN_CFG_NAME)
    try:
        with open(path, encoding="utf-8-sig") as f:
            cfg = _json.load(f)
        base = str(cfg.get("bridge_url") or "").strip()
        if base:
            return base.rstrip("/")
    except Exception:
        pass
    return "http://127.0.0.1:9003"


def _bridge_json(path: str) -> dict:
    """调桥的 HTTP 接口。"""
    with urllib.request.urlopen(
        _bridge_base() + path, timeout=300, context=_ssl_ctx()
    ) as r:
        return json.loads(r.read().decode("utf-8"))
def _douyin_extractor():
    """插件自带的抖音解析器（dycore.douyin）；导入失败就当没有。"""
    try:
        if HERE not in sys.path:
            sys.path.append(HERE)  # 末尾插入：只为了让 dycore 能被 import，不抢别的模块名
        from dycore.douyin import DouyinExtractor

        return DouyinExtractor
    except Exception as e:
        _vision_debug("插件内解析器不可用：%s %s" % (type(e).__name__, str(e)[:80]))
        return None


def _download_douyin_local(url: str, out: str) -> dict:
    """用插件自带解析器直接下抖音视频（本地补丁(toolsmove_20261205)）。

    以前只借 core/data/tools 里别的插件装的解析器：别人机器上没这个目录，
    看视频就只能退到桥抓流，标题/作者也拿不到。现在插件自带一份，
    画质仍按解析器里的规则挑（短边 ≤720、同档优先 H.264）。
    """
    ex_cls = _douyin_extractor()
    if ex_cls is None:
        raise RuntimeError("插件内没有可用的抖音解析器")

    async def _parse():
        ex = ex_cls(timeout=20.0)
        target = url
        try:
            target = await ex.resolve_short_url(url)
        except Exception:
            pass
        r = await ex.parse(target)
        if not r:
            r = await ex.parse(url)
        return r

    r = asyncio.run(_parse())
    if not r:
        raise RuntimeError("抖音解析失败")
    urls = list(getattr(r, "video_urls", None) or [])
    if getattr(r, "video_url", None):
        urls.insert(0, r.video_url)
    last = None
    for u in urls[:4]:
        try:
            req = urllib.request.Request(
                u,
                headers={
                    "User-Agent": _HTTP_UA,
                    "Referer": "https://www.douyin.com/",
                },
            )
            with urllib.request.urlopen(req, timeout=90, context=_ssl_ctx()) as resp:
                data = resp.read()
            if data and len(data) > 20000:
                with open(out, "wb") as f:
                    f.write(data)
                return {
                    "title": getattr(r, "title", "") or "",
                    "author": getattr(r, "author", "") or "",
                    "duration_ms": getattr(r, "duration", 0) or 0,
                }
            last = RuntimeError("下载内容过小（%d 字节）" % len(data or b""))
        except Exception as e:
            last = e
    raise last if last else RuntimeError("下载失败")


def _download_ytdlp_module(url: str, out: str) -> dict:
    """非抖音链接的兜底下载：用 yt_dlp 模块（B站等），优先 720p 合成 mp4。

    本地补丁(bililink_20261207)：打包版机器上没有 data/tools/video_watch，
    以前非抖音链接直接报错；这里改成自给自足。
    """
    try:
        import yt_dlp
    except Exception as e:
        raise RuntimeError("没有 yt-dlp（pip install yt-dlp）：%s" % e)
    if os.path.exists(out):
        try:
            os.remove(out)
        except Exception:
            pass
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "format": "bv*[height<=720]+ba/b[height<=720]/bv*+ba/b",
        # 优先 H.264：AV1 在部分 ffmpeg 构建里解不了，抽帧会失败
        "format_sort": ["vcodec:h264", "res:720"],
        "merge_output_format": "mp4",
        "outtmpl": out,
        "retries": 2,
        "socket_timeout": 30,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            )
        },
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except Exception as e:
        raise RuntimeError("yt-dlp 下载失败: %s" % str(e)[:200])
    if not os.path.isfile(out) or os.path.getsize(out) < 1024:
        raise RuntimeError("yt-dlp 下载内容过小")
    info = info or {}
    return {
        "title": str(info.get("title") or ""),
        "author": str(info.get("uploader") or ""),
        "duration_ms": int((info.get("duration") or 0) * 1000),
    }


def _download(url: str, out: str) -> dict:
    vw = _vw_safe()
    if os.path.isfile(url):
        import shutil

        shutil.copy2(url, out)
        return {"title": os.path.basename(url), "author": "", "duration_ms": 0}
    last = None
    if "douyin" in url:
        import re as _re

        m = _re.search(r"/video/(\d+)", url)
        mid = m.group(1) if m else ""
        # 1) 插件自带的解析器（本地补丁(toolsmove_20261205)：不依赖 data/tools）
        try:
            return _download_douyin_local(url, out)
        except Exception as e:
            last = e
            _vision_debug(
                "插件内解析器没成：%s %s" % (type(e).__name__, str(e)[:80])
            )
        # 2) 老路：data/tools 里别人装的解析器（这台机器上如果还有）
        if vw is not None:
            try:
                return vw._download_douyin(url, out)
            except Exception as e:
                last = e
        msg = str(last or "")
        # 解析明确说"没有视频候选地址" → 基本是图文作品。
        # 直接抛错交给 _watch_post 走图文，不再开浏览器兜底标签页：
        # 否则图文会连开两个标签页（video_file + post_detail），页面一直闪。
        if ("所有视频候选地址" in msg) or ("抖音解析失败" in msg):
            raise last
        # 2) 本地解析失败 → 退到桥的 /video_file（按 modal_id 开页抓流）。
        #    本地补丁(ffauto_20261203)：别人机器没有 data/tools，看视频链要自给自足。
        if mid:
            try:
                import urllib.parse as _up

                d = _bridge_json(
                    "/video_file?modal_id=" + mid
                    + "&out=" + _up.quote(out, safe="")
                )
                if d.get("ok") and os.path.isfile(out) and os.path.getsize(out) > 1024:
                    return {"title": "", "author": "", "duration_ms": 0}
            except Exception as e:
                last = e
        raise last if last else RuntimeError("下载失败")
    # 本地补丁(bililink_20261207)：非抖音链接先走 data/tools 的 yt-dlp（机器上有就用），
    # 没有就退回 yt_dlp 模块（requirements 里装了），保证打包版也能下 B站。
    for attempt in range(2):
        if vw is not None:
            try:
                return vw._download_ytdlp(url, out)
            except Exception as e:
                last = e
        try:
            return _download_ytdlp_module(url, out)
        except Exception as e:
            last = e
        import time as _t
        _t.sleep(2 + attempt * 2)
    raise last if last else RuntimeError("下载失败")


def _split_clips(mp4: str, workdir: str, duration: float) -> list:
    """切片方案照搬成熟实现（B 站插件 inspection_intervals）：
    ≤180 秒 → 0-60 / 60-120 / 120-180 三段；
    >180 秒 → 开头 60 秒、中间 60 秒、结尾 60 秒三段。
    """
    if duration <= 0:
        return [(mp4, 0.0, 0.0)]
    if duration <= 180:
        spans = [(o, min(o + 60, duration)) for o in (0, 60, 120) if o < duration]
    else:
        spans = [
            (0, 60),
            ((duration - 60) / 2, (duration + 60) / 2),
            (duration - 60, duration),
        ]
    ffmpeg = _ffmpeg_path()
    if not ffmpeg:
        raise RuntimeError("没有可用的 ffmpeg（自动下载失败，详见 vision_debug.log）")
    clips = []
    for i, (begin, finish) in enumerate(spans):
        out = os.path.join(workdir, f"clip_{i}.mp4")
        try:
            subprocess.run(
                [ffmpeg, "-y", "-ss", f"{begin:.1f}", "-t", f"{max(0.5, finish - begin):.1f}",
                 "-i", mp4, "-c", "copy", out],
                capture_output=True, timeout=180,
            )
        except Exception:
            continue
        if os.path.isfile(out) and os.path.getsize(out) > 0:
            clips.append((out, begin, finish - begin))
    return clips or [(mp4, 0.0, duration)]


def _frames_of(clip: str, workdir: str, count: int = 0, mode: str = "uniform") -> list:
    """从一个片段里抽帧，返回 [(路径, 相对秒数)]。

    count 为 0 时按 2 秒一帧算（最少 4 张、最多 40 张）。
    """
    duration = _probe_duration_ff(clip)
    if duration <= 0:
        duration = 1.0
    if not count:
        count = max(4, min(40, int(duration / 2.0 + 0.5) or 4))
    if mode == "adaptive" and duration >= 6:
        _ad = _frames_adaptive(clip, workdir, count, duration)
        if _ad:
            return _ad
    ffmpeg = _ffmpeg_path()
    if not ffmpeg:
        return []
    out = []
    for i in range(count):
        t = duration * (i + 0.5) / count
        path = os.path.join(workdir, f"f_{os.path.basename(clip)}_{i}.jpg")
        try:
            subprocess.run(
                [ffmpeg, "-y", "-ss", f"{t:.2f}", "-i", clip,
                 "-frames:v", "1", "-vf", f"scale={FRAME_W}:{FRAME_H}",
                 "-q:v", "3", path],
                capture_output=True, timeout=60,
            )
        except Exception:
            continue
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            out.append((path, round(t, 1)))
    return out


def _frames_adaptive(clip: str, workdir: str, target: int, duration: float) -> list:
    """按画面变化分配帧：密集抽 2fps → 灰度差算变化曲线 → 累计权重挑 target 帧。

    只解一次码：抽出来的密图本身就是拼图尺寸，挑中的直接用。
    任何一步失败都返回空列表，调用方自动回退到均匀抽。
    """
    import glob

    ffmpeg = _ffmpeg_path()
    if not ffmpeg:
        return []
    try:
        from PIL import Image, ImageChops, ImageStat
    except Exception:
        return []
    rate = 2.0
    dense_dir = os.path.join(workdir, "dense_%d" % (abs(hash(clip)) % 100000))
    try:
        os.makedirs(dense_dir, exist_ok=True)
        subprocess.run(
            [ffmpeg, "-y", "-i", clip,
             "-vf", "fps=%g,scale=%d:%d" % (rate, FRAME_W, FRAME_H),
             "-q:v", "3", os.path.join(dense_dir, "d_%05d.jpg")],
            capture_output=True, timeout=180,
        )
    except Exception:
        return []
    files = sorted(glob.glob(os.path.join(dense_dir, "d_*.jpg")))
    if len(files) < 3:
        return []
    smalls = []
    for p in files:
        try:
            smalls.append(Image.open(p).convert("L").resize((96, 54)))
        except Exception:
            smalls.append(None)
    scores = []
    prev = None
    for im in smalls:
        if im is None or prev is None:
            scores.append(0.0)
        else:
            diff = ImageChops.difference(prev, im)
            scores.append(float(ImageStat.Stat(diff).mean[0]))
        if im is not None:
            prev = im
    # 3 点中值平滑：压掉硬切/闪光造成的单帧尖峰
    smoothed = []
    for i in range(len(scores)):
        win = scores[max(0, i - 1): i + 2]
        smoothed.append(sorted(win)[len(win) // 2])
    top = max(smoothed) or 1.0
    # 开方软化 + 保底 0.15：静止段也至少分到少量帧
    weights = [((s / top) ** 0.5) + 0.15 for s in smoothed]
    total = sum(weights) or 1.0
    targets = [(k + 0.5) / target * total for k in range(target)]
    picked, acc, k = [], 0.0, 0
    for i, w in enumerate(weights):
        acc += w
        while k < len(targets) and acc >= targets[k]:
            picked.append(i)
            k += 1
        if k >= len(targets):
            break
    out, seen = [], set()
    for i in picked:
        if i in seen or i >= len(files):
            continue
        seen.add(i)
        out.append((files[i], round(i / rate, 1)))
    return out


def _sheets(frames: list, workdir: str, tag: str = "") -> list:
    """把抽出来的帧按 3×3 拼成若干张拼图，返回 [(拼图路径, 说明文字)]。

    拼图能把"每段 30 张图"压成"每段 4 张图"，请求里的图片数量少了，
    视觉模型那边不容易因为图太多而失败。
    本地补丁(nopil_20261204)：PIL 不可用就返回空（这条没看成）——
    原来退回"单帧直发"，一段视频塞 30 张原图，纯烧钱。
    """
    if not frames:
        return []
    try:
        from PIL import Image
    except Exception:
        return []

    per = SHEET_COLS * SHEET_ROWS
    sheets = []
    for s in range(0, len(frames), per):
        chunk = frames[s:s + per]
        canvas = Image.new(
            "RGB", (FRAME_W * SHEET_COLS, FRAME_H * SHEET_ROWS), (0, 0, 0)
        )
        for idx, (p, _ts) in enumerate(chunk):
            try:
                im = Image.open(p).convert("RGB")
                if im.size != (FRAME_W, FRAME_H):
                    im = im.resize((FRAME_W, FRAME_H))
            except Exception:
                continue
            canvas.paste(
                im, ((idx % SHEET_COLS) * FRAME_W, (idx // SHEET_COLS) * FRAME_H)
            )
        out = os.path.join(workdir, f"sheet_{tag}_{len(sheets)}.jpg")
        try:
            canvas.save(out, "JPEG", quality=85)
        except Exception:
            continue
        if not (os.path.isfile(out) and os.path.getsize(out) > 0):
            continue
        first, last, n = chunk[0][1], chunk[-1][1], len(chunk)
        sheets.append(
            (
                out,
                f"{first}-{last} 秒（{n} 帧）",
            )
        )
    return sheets or [(p, f"约 {ts} 秒处") for p, ts in frames]


def _shrink_clip(clip: str, workdir: str) -> str:
    """片段过大时压一下，保证能送进模型。"""
    out = os.path.join(workdir, "small_" + os.path.basename(clip))
    try:
        ffmpeg = _ffmpeg_path()
        if not ffmpeg:
            return ""
        subprocess.run(
            [ffmpeg, "-y", "-i", clip, "-vf", "scale=-2:720",
             "-c:v", "libx264", "-crf", "30", "-preset", "veryfast",
             "-an", out],
            capture_output=True, timeout=180,
        )
        if os.path.isfile(out) and os.path.getsize(out) > 0:
            return out
    except Exception:
        pass
    return ""


def _is_rate_limited(e: Exception) -> bool:
    """429 属于确定性失败，重试只是白等。"""
    if getattr(e, "code", None) == 429:
        return True
    s = str(e).lower()
    return "429" in s or "too many requests" in s or "rate limit" in s


def _image_mime(path: str) -> str:
    """本地补丁(post_20261128)：按文件头判断图片格式，别一律当 jpeg。"""
    try:
        with open(path, "rb") as f:
            head = f.read(12)
    except Exception:
        return "image/jpeg"
    if head[:2] == b"\xff\xd8":
        return "image/jpeg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:3] == b"GIF":
        return "image/gif"
    return "image/jpeg"


def _describe_frames(frames: list, prompt: str, cfg: dict) -> str:
    """把若干关键帧按顺序交给视觉模型，返回描述。"""
    if not frames:
        return ""
    content = []
    for i, (path, ts) in enumerate(frames):
        with open(path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode()
        content.append(
            {
                "type": "image_url",
                # 本地补丁(post_20261128)：图文作品常是 webp
                "image_url": {"url": f"data:{_image_mime(path)};base64,{b64}"},
            }
        )
        if isinstance(ts, str):
            content.append({"type": "text", "text": "（第%d张：%s）" % (i + 1, ts)})
        elif isinstance(ts, float):
            content.append(
                {"type": "text", "text": "（第%d张：%s 秒处）" % (i + 1, ts)}
            )
        else:
            content.append(
                {"type": "text", "text": f"（第{i + 1}张，约 {ts} 秒处）"}
            )
    content.append({"type": "text", "text": prompt})

    payload = {
        "model": cfg["model"],
        "messages": [{"role": "user", "content": content}],
        "temperature": 0.3,
    }
    if cfg.get("max_tokens"):
        payload["max_tokens"] = int(cfg["max_tokens"])
    req = urllib.request.Request(
        cfg["base"] + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {cfg['key']}",
            # 本地补丁(ocvision_20261202)：opencode 网关在 Cloudflare 后面，
            # 默认 Python-urllib UA 会被 "error code: 1010" 拦掉，必须伪装浏览器
            "User-Agent": _HTTP_UA,
            "Accept": "application/json",
            "Accept-Language": "zh-CN,zh;q=0.9",
        },
        method="POST",
    )
    # 本地补丁(ocvision_20261202)：opencode go 必须带 x-opencode-session，否则 400
    if "opencode" in str(cfg.get("base") or "").lower():
        req.add_header("x-opencode-session", "astrbot-douyin-vision")
    ctx = _ssl_ctx()
    last_err = None
    # 本地补丁(one_try_20261128)：首要模型只试一次，失败立刻走兜底，不再退避重试
    for attempt in range(1):
        try:
            with urllib.request.urlopen(req, timeout=180, context=ctx) as r:
                data = json.loads(r.read().decode("utf-8"))
            text = (data["choices"][0]["message"]["content"] or "").strip()
            if not text:
                raise RuntimeError("视觉模型返回空内容")
            return text
        except Exception as e:
            last_err = e
            # ===== RATE_LIMIT_PATCH（2026-11-28）=====
            # 原来 429 也照样退避重试三次，每段白等 70 秒（4s/10s/16s + 请求时间），
            # 三段一条视频就是三分半。429 是确定性失败，直接抛出去走兜底。
            if _is_rate_limited(e):
                raise
            # 本地补丁(one_try_20261128)：只试一次，不等
            break
    raise last_err if last_err else RuntimeError("视觉调用失败")

def _fetch_image(url: str, out_path: str) -> bool:
    """下载图文作品的图片（带 Referer，否则会被拒）。"""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
            ),
            "Referer": "https://www.douyin.com/",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60, context=_ssl_ctx()) as r:
            body = r.read()
        if len(body) > 1024:
            with open(out_path, "wb") as f:
                f.write(body)
            return True
    except Exception:
        pass
    return False


def _post_modal_id(url: str) -> str:
    """本地补丁(post_20261128)：从各种抖音链接里取作品 ID（短链走桥解析）。"""
    import re as _re
    import urllib.parse

    u = str(url or "")
    m = _re.search(r"/(?:video|note|slides)/(\d+)", u) or _re.search(
        r"modal_id=(\d+)", u
    )
    if m:
        return m.group(1)
    try:
        d = _bridge_json("/resolve_link?url=" + urllib.parse.quote(u, safe=""))
    except Exception:
        return ""
    return str((d or {}).get("modal_id") or "")


def _post_collage(frames: list, workdir: str, per_sheet: int = 4) -> list:
    """本地补丁(postgrid_20261128)：把图文配图拼成 2x2 宫格（每格 960，画布 1920）。

    4 张一版，按 左→右、上→下 摆；不足 4 张留白。PIL 不可用时退回原图列表。
    """
    src = [p for p, _ in frames if os.path.isfile(p)]
    if not src:
        return []
    try:
        from PIL import Image as _Img
    except Exception:
        # 本地补丁(nopil_20261204)：PIL 不可用返回空——不把 6 张原图直接丢给模型烧钱
        return []
    cell = 960
    out: list[str] = []
    for si in range(0, len(src), per_sheet):
        chunk = src[si : si + per_sheet]
        canvas = _Img.new("RGB", (cell * 2, cell * 2), (255, 255, 255))
        for idx, p in enumerate(chunk):
            try:
                im = _Img.open(p).convert("RGB")
            except Exception:
                continue
            im.thumbnail((cell, cell))
            x = (idx % 2) * cell + (cell - im.width) // 2
            y = (idx // 2) * cell + (cell - im.height) // 2
            canvas.paste(im, (x, y))
        outp = os.path.join(workdir, f"post_sheet_{si // per_sheet + 1}.jpg")
        try:
            canvas.save(outp, "JPEG", quality=88)
            out.append(outp)
        except Exception:
            return src
    return out or src


def _watch_post(
    url: str,
    workdir: str,
    cfg: dict,
    describe: bool = True,
    sheet_paths: list | None = None,
) -> dict:
    """图文作品：取正文；describe 时转述配图，自己看时把配图交回会话。"""
    mid = _post_modal_id(url)
    if not mid:
        return {}
    try:
        detail = _bridge_json(f"/post_detail?modal_id={mid}")
    except Exception:
        return {}
    desc = str(detail.get("desc") or "").strip()
    # 本地补丁(notefixc_20261204)：判定放宽——og meta 的 desc 是单行的
    # （"@作者 · 时间 图文 正文…"），原判定要求"图文"独立成行，常常判失败
    # 导致浮页开两次。现在 post_detail 已按容器过滤图源（视频作品过滤后
    # 没有非封面图），视频防误判交给"没有真图就退回"。
    _all_imgs = [str(u) for u in (detail.get("images") or [])]
    # 本地补丁(notefixc_20261204)：不再 or _all_imgs 兜底——图源已干净，
    # 全被滤掉说明是视频作品，塞回封面正是当初混图的通道。
    imgs = [u for u in _all_imgs if "sc=cover" not in u]
    if "图文" not in desc and not imgs:
        # 视频作品下载失败了，别拿它的封面配图当"图文"来描述
        return {}
    if not desc and not imgs:
        return {}

    descs = []
    if imgs:
        frames = []
        for i, u in enumerate(imgs[:6]):
            p = os.path.join(workdir, f"post_{i}.jpg")
            if _fetch_image(u, p):
                frames.append((p, i))
        # 本地补丁(post_20261128)：自己看模式不转述，把配图交给会话
        if frames and not describe:
            if sheet_paths is not None:
                # 本地补丁(postgrid_20261128)：配图拼成 2x2 宫格再交回会话
                sheet_paths.extend(_post_collage(frames, workdir))
            return {
                "ok": True,
                "is_post": True,
                "title": desc[:60],
                "author": "",
                "duration": 0,
                "segments": 0,
                "descriptions": [],
                "transcript": "",
                "asr_note": "",
                "post_text": desc,
                "sheets": sheet_paths if sheet_paths is not None else [],
            }
        if frames:
            # 本地补丁(postcollage_desc_20261128)：转述也先拼 2x2 宫格再交给视觉模型，
            # 6 张原图 -> 最多 2 张宫格，图 token 省五分之四，429 概率也低。
            _collages = _post_collage(frames, workdir)
            # 本地补丁(nopil_20261204)：拼不出宫格（无 PIL）就不转述——
            # 原来退回 6 张原图直接发，纯烧钱；正文仍随结果返回。
            _for_model = [(p, i) for i, p in enumerate(_collages)]
            # 本地补丁(unifyview_20261203)：describe 只转述不发图——
            # 原来这里把宫格也塞回会话（事实上的 both），导致图文不受开关控制。
            ask = (
                "这是一篇抖音图文作品的配图，按 2x2 拼成了宫格图（每张从左到右、从上到下）。"
                "用 1-3 句话说清图片内容，有文字就把关键文字读出来。不要评论好坏。"
            )
            try:
                _t = _describe_frames(_for_model, ask, cfg)
                if _t:
                    descs.append(_t)
            except Exception as e1:
                # 本地补丁(post_20261128)：首要模型限流/失败时换兜底模型再试一次
                _fb = _fallback_cfg()
                if not _fb.get("key"):
                    descs.append(f"（图片没看成：{type(e1).__name__}）")
                else:
                    try:
                        _t2 = _describe_frames(_for_model, ask, _fb)
                        if _t2:
                            descs.append(_t2)
                        _vision_debug("图文转述用兜底模型 %s 成功" % _fb.get("model"))
                    except Exception as e2:
                        descs.append(
                            f"（图片没看成：{type(e1).__name__} -> {type(e2).__name__}）"
                        )

    return {
        "ok": True,
        "is_post": True,
        "title": desc[:60],
        "author": "",
        "duration": 0,
        "segments": len(descs),
        "descriptions": [f"[图文] {d}" for d in descs] if descs else [],
        "transcript": "",
        "asr_note": "",
        "post_text": desc,
        # 本地补丁(both_20261128)：both 模式下宫格也要交回会话
        "sheets": sheet_paths if sheet_paths is not None else [],
    }



_LOCAL_ASR = None


def _stt_cfg() -> dict:
    """音频转写模型：只看插件面板 ⑤「音频转写模型」填了什么。

    留空      → {}，走本地 SenseVoice（不再自动去 AstrBot 里找任何 whisper 服务商）
    供应商ID/模型名 → 走该供应商的云端 /audio/transcriptions
    """
    try:
        path = os.path.join(
            DATA, "config", PLUGIN_CFG_NAME
        )
        with open(path, encoding="utf-8-sig") as f:
            raw = str(json.load(f).get("stt_model") or "").strip().replace("／", "/")
    except Exception as e:
        _vision_debug("读插件配置失败（stt_model）: %s" % e)
        raw = ""
    if not raw:
        return {}
    if "/" not in raw:
        _vision_debug("面板 stt_model=%s：缺供应商ID/（应为 供应商ID/模型名），忽略" % raw)
        return {}
    source, _, bare = raw.partition("/")
    source, bare = source.strip(), bare.strip()
    fb = _provider_from_astrbot(source)
    if not fb.get("key"):
        _vision_debug("面板 stt_model=%s：供应商 %s 没配 key，忽略" % (raw, source))
        return {}
    base = (fb.get("base") or "").rstrip("/")
    if "/v1" not in base:
        base += "/v1"
    return {"key": fb["key"], "base": base, "model": bare}


def _transcribe_cloud(mp4: str, workdir: str) -> dict:
    """云端音频转写：按面板 stt_model 指定的供应商 POST /audio/transcriptions。"""
    cfg = _stt_cfg()
    if not cfg:
        return {"text": "", "ok": False, "reason": "未配置云端转写（面板 ⑤ 音频转写模型）"}
    mp3 = os.path.join(workdir, "audio_stt.mp3")
    try:
        ff = _ffmpeg_path()
        if not ff:
            return {"text": "", "ok": False, "reason": "没有 ffmpeg，抽不了音轨"}
        # 本地补丁(asrlen_20261205)：不再截前 300 秒，整条音轨都送云端转写
        subprocess.run(
            [ff, "-y", "-i", mp4, "-vn", "-ac", "1", "-ar", "16000",
             "-b:a", "48k", mp3],
            capture_output=True, timeout=600,
        )
    except Exception as e:
        return {"text": "", "ok": False, "reason": f"抽音轨失败 {type(e).__name__}"}
    if not os.path.isfile(mp3) or os.path.getsize(mp3) < 512:
        return {"text": "", "ok": False, "reason": "抽音轨失败（音轨可能不存在）"}
    boundary = "----dyvision%d" % int(time.time() * 1000)
    with open(mp3, "rb") as f:
        audio = f.read()
    parts = [
        (
            "--%s\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n%s\r\n"
            % (boundary, cfg["model"])
        ).encode("utf-8"),
        (
            "--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.mp3\"\r\n"
            "Content-Type: audio/mpeg\r\n\r\n" % boundary
        ).encode("utf-8")
        + audio
        + b"\r\n",
        ("--%s--\r\n" % boundary).encode("utf-8"),
    ]
    req = urllib.request.Request(
        cfg["base"] + "/audio/transcriptions",
        data=b"".join(parts),
        headers={
            "Content-Type": "multipart/form-data; boundary=" + boundary,
            "Authorization": "Bearer " + cfg["key"],
            "User-Agent": _HTTP_UA,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=600, context=_ssl_ctx()) as r:
            data = json.loads(r.read().decode("utf-8"))
        text = str(data.get("text") or "").strip()
        if not text:
            return {"text": "", "ok": False, "reason": "转写返回空"}
        return {"text": text, "ok": True, "reason": ""}
    except Exception as e:
        return {"text": "", "ok": False, "reason": f"转写失败 {type(e).__name__} {str(e)[:80]}"}


def _local_asr_dir() -> str:
    """本地 SenseVoice(ONNX) 模型目录。

    优先用 AstrBot「供应商」里 id=sensevoice 那条的 stt_model；
    那条被删/没配时，回落到插件数据目录里自带的模型，不再依赖任何面板配置。
    """
    try:
        cfgp = os.path.join(DATA, "cmd_config.json")
        with open(cfgp, encoding="utf-8-sig") as f:
            d = json.load(f)
        for pv in d.get("provider", []):
            if isinstance(pv, dict) and str(pv.get("id")) == "sensevoice":
                p = str(pv.get("stt_model") or "").strip()
                if p and os.path.isdir(p):
                    return p
    except Exception:
        pass
    for cand in (
        os.path.join(DATA, "models", "iic", "SenseVoiceSmall-onnx"),
        os.path.join(DATA, "models", "iic", "SenseVoiceSmall"),
    ):
        if os.path.isdir(cand):
            return cand
    return ""



def _local_asr_model():
    """本地 SenseVoice(ONNX) 单例，加载失败返回 None。"""
    global _LOCAL_ASR
    if _LOCAL_ASR is not None:
        return _LOCAL_ASR or None
    try:
        from funasr_onnx import SenseVoiceSmall

        d = _local_asr_dir()
        if not d or not os.path.isdir(d):
            _LOCAL_ASR = False
            return None
        _LOCAL_ASR = SenseVoiceSmall(d, quantize=True, batch_size=16)
        _vision_debug(f"本地 SenseVoice 已加载：{d}")
    except Exception as e:
        _vision_debug(f"本地 SenseVoice 加载失败：{type(e).__name__} {e}")
        _LOCAL_ASR = False
    return _LOCAL_ASR or None


def _local_transcribe(path: str) -> dict:
    m = _local_asr_model()
    if not m:
        return {"ok": False, "reason": "本地模型不可用"}
    try:
        from funasr_onnx.utils.postprocess_utils import rich_transcription_postprocess

        # 本地补丁(asrfix_20261203)：funasr_onnx 不吃 mp4（返回空结果不报错），
        # 之前一直静默失败、每次都掉云端。先用 ffmpeg 抽 16k 单声道 wav 再喂模型。
        wav = os.path.join(tempfile.gettempdir(), "asr_%d.wav" % (int(time.time() * 1000) % 10 ** 9))
        ff = _ffmpeg_path()
        if not ff:
            return {"ok": False, "reason": "没有 ffmpeg，抽不了音轨"}
        subprocess.run(
            [ff, "-y", "-i", path, "-t", "300", "-vn", "-ac", "1", "-ar", "16000", wav],
            capture_output=True, timeout=120,
        )
        if not os.path.isfile(wav) or os.path.getsize(wav) < 512:
            return {"ok": False, "reason": "抽音轨失败（音轨可能不存在）"}
        res = m(wav, language="auto", use_itn=True)
        raw = res[0] if res else ""
        text = rich_transcription_postprocess(raw)
        if not text and "<|nospeech|>" in str(raw):
            # 本地补丁(asrfix_20261203)：模型明确说没语音——这不是失败，
            # 别让上层拿去云端幻觉出歌词
            return {"ok": False, "reason": "无语音", "nospeech": True}
        return {"ok": bool(text), "text": text}
    except Exception as e:
        return {"ok": False, "reason": f"本地转写失败 {type(e).__name__}"}


def _asr_available() -> bool:
    """有没有音频转写能力：面板填了云端模型算有，本地 SenseVoice 能加载也算有。"""
    try:
        if _stt_cfg():
            return True
        return _local_asr_model() is not None
    except Exception:
        return False




def _asr_worker(mp4: str, workdir: str, box: dict) -> None:
    """后台转写：结果塞进 box["r"]，异常也转成失败结果，不往外抛。

    本地补丁(asrpar_20261205)：转写和抽帧/视觉互不依赖，原来串行，
    抽帧那几十秒里云端转写只能干等；改成先起线程，用的时候再收。
    """
    try:
        if _stt_cfg():
            _vision_debug("转写：云端（面板 stt_model）")
            r = _transcribe_cloud(mp4, workdir)
            # 本地补丁(asrlog_20261207)：失败原因别吞掉，否则只看到"没有音频文字"
            if not r.get("ok") or not str(r.get("text") or "").strip():
                _vision_debug("转写失败：%s" % (r.get("reason") or "返回空"))
            else:
                _vision_debug("转写完成：%d 字" % len(str(r.get("text") or "")))
            box["r"] = r
        else:
            _vision_debug("转写：本地 SenseVoice（面板 stt_model 留空）")
            box["r"] = _local_transcribe(mp4)
    except Exception as e:
        box["r"] = {
            "ok": False,
            "reason": "转写异常 %s %s" % (type(e).__name__, str(e)[:60]),
        }


def _summarize_transcript(text: str, limit: int) -> str:
    """转写稿超过 limit 字时，调面板 ⑧ 的转述模型压成摘要；模型不可用才硬截断。

    本地补丁(asrsum_20261205)：以前是 [:ASR_MAX_CHARS] 直接扔掉后半段，
    超过上限的内容整段消失；改成先让模型压缩，保留原话和关键信息。
    """
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    ask = (
        "下面是一条视频的音频转写稿，可能有错别字、缺标点、重复。\n"
        "请压缩成不超过 %d 字的摘要：保留谁说了什么（原话尽量保留）、发生了"
        "什么、关键人名和数字；不评价、不引申、不编造。\n"
        "直接输出压缩后的稿子，不要任何解释。\n\n%s" % (limit, text)
    )
    for cfg in (_vision_cfg(), _fallback_cfg()):
        if not (cfg or {}).get("key"):
            continue
        payload = {
            "model": cfg["model"],
            "messages": [{"role": "user", "content": ask}],
            "temperature": 0.2,
            "max_tokens": 3000,
        }
        req = urllib.request.Request(
            str(cfg["base"]).rstrip("/") + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + cfg["key"],
                "User-Agent": _HTTP_UA,
                "Accept": "application/json",
            },
            method="POST",
        )
        if "opencode" in str(cfg.get("base") or "").lower():
            req.add_header("x-opencode-session", "astrbot-douyin-asrsum")
        try:
            with urllib.request.urlopen(req, timeout=180, context=_ssl_ctx()) as r:
                data = json.loads(r.read().decode("utf-8"))
            out = (data["choices"][0]["message"]["content"] or "").strip()
            if out:
                _vision_debug(
                    "转写 %d 字超过 %d，用 %s 压成 %d 字"
                    % (len(text), limit, cfg.get("model"), len(out))
                )
                return out[:limit]
        except Exception as e:
            _vision_debug(
                "转写压缩失败（%s）：%s %s"
                % (cfg.get("model"), type(e).__name__, str(e)[:60])
            )
    _vision_debug("转写 %d 字超过 %d 且没有可用模型，硬截断" % (len(text), limit))
    return text[:limit]


# 本地补丁(vprompt_20261204)：画面描述提示词的内置默认（原面板项退役，
# 用户现用提示词升级而来）。watch 的 prompt 留空时用它。
_DEFAULT_PROMPT = '这是同一条视频里的连续画面（按时间顺序）。\n按时间顺序详细地以讲故事的方式讲清楚这个视频：视频是什么风格，人物为主的视频着重写人物长什么样（相貌，穿搭，身材，风格）、在什么地方、有什么动作，你认为是在干什么，发生了什么；人物不为主（风景/静物/器械等为主）则写景物、物体的动态变化，发生了什么；纯文本类型的视频如聊天记录截图、帖子截图，就表明这是图片中文字，并且文字或对话尽量原样复述，话是谁说的也要说清楚\n标注你认为重要的字幕或文字，没有就不写。\n语气自然，像聊天一样\n字数上限＝图数✖70字，只描述，不脱离画面凭空编故事，不评价内容，禁止总结视频表达、体现、展现了什么'


ASR_MAX_CHARS = 1500


def _frame_divisor(duration: float) -> float:
    """按总时长决定平均多少秒一帧（本地补丁(frametier_20261205)）。"""
    if duration <= 14:
        # 本地补丁(tinyclip_20261206)：14 秒以内 1 秒 2 帧，短片看得更细
        return 0.5
    if duration < 60:
        # 本地补丁(shortclip_20261205)：一分钟内 1 秒一帧，整条完整覆盖
        return 1
    if duration < 3 * 60:
        # 1–3 分钟用 1.5 秒一帧：从 1 秒过渡到 2 秒，避免一刀切
        return 1.5
    if duration <= 8 * 60:
        return 2
    if duration <= 15 * 60:
        return 3
    if duration <= 20 * 60:
        return 4
    if duration <= 30 * 60:
        return 5
    return 10


def _frames_whole(clip: str, workdir: str, target: int) -> list:
    """整条视频一次抽稠密帧，再按画面变化挑 target 帧：不切段、不设时长上限。

    稠密帧率取 min(6fps, target*3/时长)，保证候选帧至少是目标帧的三倍，
    权重挑选才有意义；PIL 不可用时退回等间隔取样。
    """
    import glob

    duration = _probe_duration_ff(clip)
    if duration <= 0:
        return []
    target = max(4, int(target))
    ffmpeg = _ffmpeg_path()
    if not ffmpeg:
        return []
    fps = min(6.0, max(0.05, target * 3.0 / duration))
    dense_dir = os.path.join(workdir, "dense_whole")
    try:
        os.makedirs(dense_dir, exist_ok=True)
        subprocess.run(
            [ffmpeg, "-y", "-i", clip,
             "-vf", "fps=%.4f,scale=%d:%d" % (fps, FRAME_W, FRAME_H),
             "-q:v", "3", os.path.join(dense_dir, "d_%05d.jpg")],
            capture_output=True, timeout=1800,
        )
    except Exception:
        pass
    files = sorted(glob.glob(os.path.join(dense_dir, "d_*.jpg")))
    if not files:
        return []
    if len(files) <= target:
        return [(p, round(i / fps, 1)) for i, p in enumerate(files)]
    try:
        from PIL import Image, ImageChops, ImageStat
    except Exception:
        step = len(files) / float(target)
        idxs = [min(len(files) - 1, int(i * step)) for i in range(target)]
        return [(files[i], round(i / fps, 1)) for i in idxs]
    smalls = []
    for p in files:
        try:
            smalls.append(Image.open(p).convert("L").resize((96, 54)))
        except Exception:
            smalls.append(None)
    scores, prev = [], None
    for im in smalls:
        if im is None or prev is None:
            scores.append(0.0)
        else:
            scores.append(float(ImageStat.Stat(ImageChops.difference(prev, im)).mean[0]))
        if im is not None:
            prev = im
    smoothed = []
    for i in range(len(scores)):
        win = scores[max(0, i - 1): i + 2]
        smoothed.append(sorted(win)[len(win) // 2])
    top = max(smoothed) or 1.0
    weights = [((s / top) ** 0.5) + 0.15 for s in smoothed]
    total = sum(weights) or 1.0
    marks = [(k + 0.5) / target * total for k in range(target)]
    picked, acc, k = [], 0.0, 0
    for i, w in enumerate(weights):
        acc += w
        while k < len(marks) and acc >= marks[k]:
            picked.append(i)
            k += 1
        if k >= len(marks):
            break
    out, seen = [], set()
    for i in picked:
        if i in seen or i >= len(files):
            continue
        seen.add(i)
        out.append((files[i], round(i / fps, 1)))
    return out


def watch(
    url: str,
    with_asr: bool = True,
    prompt: str = "",
    keep_sheets: bool = False,
    sheet_dir: str = "",
    describe: bool = True,
    max_sheets: int = 0,
    frames_mode: str = "adaptive",
) -> dict:
    """看一条视频：分段喂给视觉模型，可选音轨转写。"""
    cfg = _vision_cfg()
    # 本地补丁(viewmode_20261128)：自己看模式下不需要视觉模型 key
    if describe and not cfg["key"]:
        return {"ok": False, "reason": "没有视觉模型 key"}
    # 本地补丁(asrgate_20261203)：with_asr 只是意愿，能不能转写看能力
    if with_asr and not _asr_available():
        with_asr = False

    workdir = tempfile.mkdtemp(prefix="vv_")
    mp4 = os.path.join(workdir, "src.mp4")
    sheet_paths: list[str] = []  # 本地补丁(viewmode_20261128)：要交给会话的抽帧拼图
    asr_box: dict = {}  # 本地补丁(asrpar_20261205)：后台转写的结果中转站
    asr_thread = None
    try:
        # 本地补丁(post_20261128)：/note、/slides 一定是图文，别白等 mp4 下载
        import re as _re2

        if _re2.search(r"/(?:note|slides)/", str(url or "")):
            post = _watch_post(
                url,
                workdir,
                cfg,
                describe=describe,
                sheet_paths=sheet_paths,
            )
            if post:
                return post
        try:
            info = _download(url, mp4)
        except Exception:
            # 图文作品没有视频文件，改抓正文 + 配图
            post = _watch_post(
                url,
                workdir,
                cfg,
                describe=describe,
                sheet_paths=sheet_paths,
            )
            if post:
                return post
            raise
        vw = _vw_safe()
        duration = _probe_duration_ff(mp4)

        # 本地补丁(frametier_20261205)：不再限制 180 秒——按总时长定目标帧数，
        # 整条视频一次抽稠密帧后按画面变化挑帧；每 180 帧（20 张拼图）喂一次模型。
        # 实测 20 张一次：8.7 MB 请求体、34 秒返回，与 4 张的 31 秒基本持平。
        divisor = _frame_divisor(duration)
        target = max(4, int(duration / divisor + 0.5))
        _vision_debug("整条观看：时长 %.1fs，%s 秒/帧，目标 %d 帧" % (duration, divisor, target))
        frames_all = _frames_whole(mp4, workdir, target)
        if not frames_all:
            raise RuntimeError("没抽到帧")

        # 本地补丁(asrpar_20261205)：等抽帧做完再起转写线程——抽帧是 CPU 打满的，
        # 跟它抢只会两边都慢；后面的视觉调用是在等网络，转写正好藏进那段等待里。
        if with_asr:
            asr_thread = threading.Thread(
                target=_asr_worker, args=(mp4, workdir, asr_box), daemon=True
            )
            asr_thread.start()
        groups = [frames_all[i:i + 180] for i in range(0, len(frames_all), 180)]
        sheet_cap = 70 if describe else 50
        _vision_debug("选中 %d 帧，分 %d 批，拼图上限 %d 张"
                      % (len(frames_all), len(groups), sheet_cap))
        descs = []
        for gi, group in enumerate(groups):
            start = group[0][1]
            sheets = _sheets(group, workdir, tag="g%d" % gi)
            if not sheets:
                continue
            room = sheet_cap - len(sheet_paths)
            if room <= 0:
                _vision_debug("拼图到上限 %s 张，剩余片段跳过" % sheet_cap)
                break
            if len(sheets) > room:
                sheets = sheets[:room]
            sheet_paths.extend(p for p, _ in sheets)
            grid = (
                f"以下 {len(sheets)} 张图是把这段视频按时间顺序拼成的 "
                f"{SHEET_COLS}×{SHEET_ROWS} 网格图，每格是一张采样帧"
                f"（间隔约 {divisor} 秒），阅读顺序为从左到右、从上到下。\n"
            )
            if not describe:
                # 本地补丁(viewmode_20261128)：不转述，图已经收进 sheet_paths
                continue
            ask = prompt or _DEFAULT_PROMPT
            if len(groups) > 1:
                ask = f"这是整条视频的第 {gi + 1}/{len(groups)} 段（约 {int(start)} 秒处开始）。" + ask
            text = ""
            try:
                text = _describe_frames(sheets, grid + ask, cfg)
            except Exception as e1:
                # 首要模型没看成（图多/限流/超时都算）→ 换兜底模型再试一次
                fb = _fallback_cfg()
                if not fb.get("key"):
                    raise RuntimeError(
                        f"首要视觉模型失败（{type(e1).__name__}），且未配置兜底模型"
                    )
                try:
                    text = _describe_frames(sheets, grid + ask, fb)
                    _vision_debug("兜底模型 %s 成功（第 %d 段）" % (fb.get("model"), gi + 1))
                except Exception as e2:
                    raise RuntimeError(
                        f"首要视觉模型失败（{type(e1).__name__}），"
                        f"兜底模型也失败（{type(e2).__name__} {str(e2)[:40]}）"
                    )
            if text:
                descs.append(f"[第{gi + 1}段 {int(start)}s] {text}")

        transcript = ""
        asr_note = ""
        parts = []
        if with_asr:
            # 本地补丁(asrpar_20261205)：这里只等后台线程的结果，走哪条路由线程自己判断
            if asr_thread is not None:
                asr_thread.join()
            r = asr_box.get("r") or {"ok": False, "reason": "转写没有返回结果"}
            if r.get("ok") and r.get("text"):
                parts.append(str(r["text"]).strip())
            elif r.get("nospeech"):
                asr_note = "（音频里没有语音，没转写）"
            elif not r.get("ok"):
                asr_note = str(r.get("reason") or "转写失败")
            raw_transcript = " ".join(parts).strip()
            if len(raw_transcript) > ASR_MAX_CHARS:
                # 本地补丁(asrsum_20261205)：超上限先让模型压缩，压不动才截断
                transcript = _summarize_transcript(raw_transcript, ASR_MAX_CHARS)
            else:
                transcript = raw_transcript

        return {
            "ok": True,
            "title": info.get("title", ""),
            "author": info.get("author", ""),
            "duration": round(duration, 1),
            "segments": len(groups),
            "descriptions": descs,
            "transcript": transcript,
            "asr_note": asr_note,
            "sheets": sheet_paths,
        }
    finally:
        import shutil

        # 本地补丁(asrpar_20261205)：删临时目录前先等后台转写收尾，别让线程踩空的文件
        if asr_thread is not None and asr_thread.is_alive():
            asr_thread.join(timeout=180)

        # 本地补丁(viewmode_20261128)：要把拼图交给会话时，先拷出持久副本再删临时目录
        if keep_sheets and sheet_dir and sheet_paths:
            try:
                os.makedirs(sheet_dir, exist_ok=True)
                saved = []
                for idx, src in enumerate(sheet_paths):
                    if not os.path.isfile(src):
                        continue
                    dst = os.path.join(sheet_dir, os.path.basename(src))
                    if os.path.exists(dst):
                        dst = os.path.join(sheet_dir, "%02d_%s" % (idx, os.path.basename(src)))
                    shutil.copy2(src, dst)
                    saved.append(dst)
                sheet_paths[:] = saved
            except Exception:
                sheet_paths.clear()
        shutil.rmtree(workdir, ignore_errors=True)


def to_text(res: dict) -> str:
    """把 watch() 的结果转成“人转述”的样子，而不是一份报告。"""
    if not res.get("ok"):
        return f"（没看成：{res.get('reason', '未知原因')}）"

    if res.get("is_post"):
        parts = []
        body = str(res.get("post_text") or "").strip()
        if body:
            parts.append("一篇图文作品，正文写着：" + body[:600])
        else:
            parts.append("一篇图文作品。")
        for d in res.get("descriptions") or []:
            d = str(d)
            if d.startswith("[图文]"):
                d = d.split("]", 1)[1].strip()
            if d:
                parts.append("配图：" + d)
        return "\n".join(parts)

    def human_duration(sec) -> str:
        try:
            sec = float(sec)
        except Exception:
            return ""
        if sec >= 180:
            return f"{int(sec // 60)} 分多钟"
        if sec >= 70:
            return "一分多钟"
        if sec >= 40:
            return "四十来秒"
        return f"{int(sec)} 秒"

    parts = []
    dur = human_duration(res.get("duration"))
    title = str(res.get("title") or "").strip()
    head = "一条 " + (dur or "") + " 的视频"
    if title:
        head += "，《" + title[:50] + "》"
    parts.append(head + "。")

    # 画面：去掉 [第N段 Xs] 这类标签，用“接着”连成一段
    descs = []
    for d in res.get("descriptions") or []:
        d = str(d).strip()
        if d.startswith("[") and "]" in d:
            d = d.split("]", 1)[1].strip()
        if d:
            descs.append(d)
    if descs:
        if len(descs) == 1:
            parts.append("【画面】" + descs[0])
        else:
            parts.append("【画面】" + "，接着".join(descs))

    tr = str(res.get("transcript") or "").strip()
    if tr:
        parts.append("【台词】" + tr)
    return "\n".join(parts)
