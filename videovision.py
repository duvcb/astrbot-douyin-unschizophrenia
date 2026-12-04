"""让视觉模型看视频：抽帧拼图后交给 opencode 的视觉模型转述。

当前做法：视频切成若干 60 秒片段，抽帧拼成 3×3 网格图，逐段交给视觉模型，
最后按顺序拼接描述。

本地补丁(ocvision_20261202)：首选 opencode_go/glm-5.3-flash，
兜底 opencode_go/deepseek-v4.1-flash；key 统一从 AstrBot 的 provider_sources 取。
"""

from __future__ import annotations

import base64
import json
import os
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.dirname(os.path.dirname(HERE))  # .../core/data
TOOLS = os.path.join(DATA, "tools")
BILI_CFG = os.path.join(
    DATA, "config", "astrbot_plugin_bilibili_ai_bot_config.json"
)
# 本地副本优先：这样删掉 B 站插件也不影响这里的看视频能力
LOCAL_VISION_CFG = os.path.join(HERE, "vision_config.json")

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
            DATA, "config", "astrbot_plugin_douyin_control_config.json"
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


# 本地补丁(releasefix_20261204)：调试日志挪到插件数据目录（安全审查要求：
# 持久化文件不得写进插件安装目录）。
_VLOG_DIR = os.path.join(DATA, "plugin_data", "astrbot_plugin_douyin_control")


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

FF_DIR = os.path.join(DATA, "plugin_data", "astrbot_plugin_douyin_control", "ffmpeg")
_FF_CACHE = {"path": "", "checked": 0.0}


def _cfg_str(key: str) -> str:
    """读插件面板配置里的字符串项（BOM 兼容）。"""
    import json as _json

    try:
        with open(
            os.path.join(DATA, "config", "astrbot_plugin_douyin_control_config.json"),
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


def _stt_cfg() -> dict:
    """音频转写配置：面板 ⑧「音频转写模型」，格式 供应商ID/模型名。

    走 OpenAI 兼容的 /audio/transcriptions 接口。留空时自动找 AstrBot 里
    标为 openai_whisper_api 类型的服务商；一个都没有就不转写。
    """
    raw = _cfg_str("stt_model")
    if raw:
        source, _, bare = raw.partition("/")
        source = source.strip() or "sensevoice"
        bare = bare.strip() or "FunAudioLLM/SenseVoiceSmall"
        fb = _provider_from_astrbot(source)
        if fb.get("key"):
            base = (fb.get("base") or "").rstrip("/")
            if "/v1" not in base:
                base += "/v1"
            return {"key": fb["key"], "base": base, "model": bare}
        _vision_debug("音频转写 %s：供应商 %s 没配 key，忽略" % (raw, source))
    # 留空：自动找音频转写类服务商（AstrBot 标为 openai_whisper_api 类型的）
    try:
        import json as _json

        with open(os.path.join(DATA, "cmd_config.json"), encoding="utf-8-sig") as f:
            d = _json.load(f)
        for s in d.get("provider_sources") or []:
            if str(s.get("type") or "") != "openai_whisper_api":
                continue
            k = s.get("key")
            key = ""
            if isinstance(k, list) and k:
                key = str(k[0]).strip()
            elif isinstance(k, str):
                key = k.strip()
            base = str(s.get("api_base") or "").strip()
            if not (key and base):
                continue
            base = base.rstrip("/")
            if "/v1" not in base:
                base += "/v1"
            # 模型按厂家猜：硅流是带命名空间的 SenseVoice，OpenAI 系默认 whisper-1
            model = (
                "FunAudioLLM/SenseVoiceSmall"
                if "siliconflow" in base.lower()
                else "whisper-1"
            )
            _vision_debug("音频转写留空：自动用 %s（%s）" % (s.get("id"), model))
            return {"key": key, "base": base, "model": model}
    except Exception as e:
        _vision_debug("自动找音频转写供应商失败: %s" % e)
    return {}


def _transcribe_cloud(mp4: str, workdir: str) -> dict:
    """云端音频转写（不再借道 video_watch，别人机器也能用）。"""
    cfg = _stt_cfg()
    if not cfg:
        return {"text": "", "ok": False, "reason": "未配置音频转写模型（面板 ⑧ 音频转写模型）"}
    mp3 = os.path.join(workdir, "audio_stt.mp3")
    try:
        ff = _ffmpeg_path()
        if not ff:
            return {"text": "", "ok": False, "reason": "没有 ffmpeg，抽不了音轨"}
        subprocess.run(
            [ff, "-y", "-i", mp4, "-t", "300", "-vn", "-ac", "1", "-ar", "16000",
             "-b:a", "48k", mp3],
            capture_output=True, timeout=180,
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
        with urllib.request.urlopen(req, timeout=180, context=_ssl_ctx()) as r:
            data = json.loads(r.read().decode("utf-8"))
        text = str(data.get("text") or "").strip()
        if not text:
            return {"text": "", "ok": False, "reason": "转写返回空"}
        return {"text": text, "ok": True, "reason": ""}
    except Exception as e:
        return {"text": "", "ok": False, "reason": f"转写失败 {type(e).__name__} {str(e)[:80]}"}




def _bridge_base() -> str:
    """桥地址：读插件配置，读不到用默认值。"""
    import json as _json

    path = os.path.join(DATA, "config", "astrbot_plugin_douyin_control_config.json")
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
        # 1) 常规解析（只试一次）；tools 不在也没关系，下面有桥的 /video_file 兜底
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
    for attempt in range(2):
        if vw is None:
            raise RuntimeError("非抖音链接需要 data/tools/video_watch 支持（本机没有）")
        try:
            return vw._download_ytdlp(url, out)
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


def _local_asr_dir() -> str:
    """从配置里取 sensevoice 提供商的本地模型目录。"""
    try:
        cfgp = os.path.join(DATA, "cmd_config.json")
        with open(cfgp, encoding="utf-8-sig") as f:
            d = json.load(f)
        for pv in d.get("provider", []):
            if isinstance(pv, dict) and str(pv.get("id")) == "sensevoice":
                return str(pv.get("stt_model") or "")
    except Exception:
        pass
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
    """有没有音频转写能力：面板配了云端模型，或本地 SenseVoice 可用。

    本地补丁(asrgate_20261203)：取代 auto_watch_mode 面板项——
    有能力就转写，没能力就只抽帧，不让人选。
    """
    if _stt_cfg():
        return True
    try:
        return _local_asr_model() is not None
    except Exception:
        return False


# 本地补丁(vprompt_20261204)：画面描述提示词的内置默认（原面板项退役，
# 用户现用提示词升级而来）。watch 的 prompt 留空时用它。
_DEFAULT_PROMPT = '这是同一条视频里的连续画面（按时间顺序）。\n按时间顺序详细地以讲故事的方式讲清楚这个视频：视频是什么风格，人物为主的视频着重写人物长什么样、在什么地方、有什么动作，你认为是在干什么，发生了什么；人物不为主（风景/静物/器械等为主）则写景物、物体的动态变化，发生了什么；纯文本类型的视频如聊天记录截图、帖子截图，就表明这是图片中文字，并且文字或对话尽量原样复述，话是谁说的也要说清楚\n标注你认为重要的字幕或文字，没有就不写。\n语气自然，像聊天一样\n上限300字，只描述，不脱离画面凭空编故事，不评价内容，禁止总结视频表达、体现、展现了什么'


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

        clips = _split_clips(mp4, workdir, duration)
        descs = []
        for i, (path, start, length) in enumerate(clips):
            ask = prompt or _DEFAULT_PROMPT
            if len(clips) > 1:
                ask = f"这是整条视频的第 {i + 1}/{len(clips)} 段（约 {int(start)} 秒处开始）。" + ask
            try:
                if os.path.getsize(path) > MAX_CLIP_BYTES:
                    small = _shrink_clip(path, workdir)
                    if small:
                        path = small
                # 抽帧 → 3×3 拼图：60 秒段从 30 张原图压成 4 张拼图
                text = ""
                frames = _frames_of(path, workdir, 0, mode=frames_mode)
                if not frames:
                    raise RuntimeError("没抽到帧")
                sheets = _sheets(frames, workdir, tag=f"clip{i}")
                # 拼图张数上限（max_sheets）：转述 150 / 看图 50，由调用方定；
                # 到量后剩余片段直接不看，避免长视频把视觉模型/上下文撑爆。
                if max_sheets and max_sheets > 0:
                    _room = int(max_sheets) - len(sheet_paths)
                    if _room <= 0:
                        _vision_debug("拼图到上限 %s 张，剩余片段跳过" % max_sheets)
                        break
                    if len(sheets) > _room:
                        sheets = sheets[:_room]
                sheet_paths.extend(p for p, _ in sheets)
                _gaps = [round(frames[i + 1][1] - frames[i][1], 1) for i in range(len(frames) - 1)]
                _even = (not _gaps) or (max(_gaps) - min(_gaps) < 2.0)
                _gap_txt = (
                    f"（间隔约 {_gaps[0]:g} 秒）" if (_even and _gaps)
                    else "（各格时间点不均，按每张图标注的时间阅读）"
                )
                grid = (
                    f"以下 {len(sheets)} 张图是把这段片段按时间顺序拼成的 "
                    f"{SHEET_COLS}×{SHEET_ROWS} 网格图，每格是一张采样帧"
                    f"{_gap_txt}，阅读顺序为从左到右、从上到下。\n"
                )
                if not describe:
                    # 本地补丁(viewmode_20261128)：不转述，图已经收进 sheet_paths
                    continue
                try:
                    text = _describe_frames(sheets, grid + ask, cfg)
                except Exception as e1:
                    # 首要模型没看成（图多/限流/超时都算）→ 换兜底模型再试一次
                    fb = _fallback_cfg()
                    _vision_debug(
                        "首要模型没看成：%s %s，改用 %s 再试"
                        % (type(e1).__name__, str(e1)[:80], fb.get("model"))
                    )
                    if not fb.get("key"):
                        raise RuntimeError(
                            f"首要视觉模型失败（{type(e1).__name__}），且未配置兜底模型"
                        )
                    try:
                        text = _describe_frames(sheets, grid + ask, fb)
                        _vision_debug("兜底模型 %s 成功（第 %d 段）" % (fb.get("model"), i + 1))
                    except Exception as e2:
                        raise RuntimeError(
                            f"首要视觉模型失败（{type(e1).__name__}），"
                            f"兜底模型也失败（{type(e2).__name__} {str(e2)[:40]}）"
                        )
            except Exception as e:
                text = f"（第 {i + 1} 段没看成：{type(e).__name__} {str(e)[:60]}）"
            if text:
                descs.append(f"[第{i + 1}段 {int(start)}s] {text}")

        transcript = ""
        asr_note = ""
        parts = []
        if with_asr:
            # 本地补丁(asrfallback_20261203)：转写只有一条路，失败就认了——
            # 面板配了 stt_model 走云端，没配走本地 SenseVoice，互不兜底。
            if _stt_cfg():
                _vision_debug("转写：用面板配置的云端模型")
                for path, start, length in clips:
                    r = _transcribe_cloud(path, workdir)
                    if r.get("ok") and r.get("text"):
                        parts.append(str(r["text"]).strip())
                    elif not r.get("ok"):
                        asr_note = str(r.get("reason") or "转写失败")
            else:
                for i, (path, start, length) in enumerate(clips):
                    r = _local_transcribe(path)
                    if r.get("ok") and r.get("text"):
                        parts.append(str(r["text"]).strip())
                    elif r.get("nospeech"):
                        asr_note = "（音频里没有语音，没转写）"
                    elif not r.get("ok"):
                        asr_note = str(r.get("reason") or "转写失败")
            transcript = " ".join(parts).strip()

        return {
            "ok": True,
            "title": info.get("title", ""),
            "author": info.get("author", ""),
            "duration": round(duration, 1),
            "segments": len(clips),
            "descriptions": descs,
            "transcript": transcript,
            "asr_note": asr_note,
            "sheets": sheet_paths,
        }
    finally:
        import shutil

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
