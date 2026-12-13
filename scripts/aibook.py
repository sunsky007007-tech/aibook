#!/usr/bin/env python3
"""Local illustrated-reader and audiobook builder. No model calls."""

import argparse
import asyncio
import base64
import hashlib
import html
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.parse
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
SR = 48000
GAPS = {"h1": 0.55, "h2": 0.48, "h3": 0.42, "p": 0.36, "li": 0.28, "fig": 0.32, "table": 0.30, "code": 0.30}
LOCAL_VOICE_PREFERENCE = ("yaoyao", "huihui")
IMG_RE = re.compile(r"!\[([^\]]*)\]\((<[^>]+>|[^)\s]+)\)")
FIG_RE = re.compile(r"【图】路径：\s*`?([^`\n]+?\.(?:png|jpe?g|gif|webp))`?", re.I)
FIG_PATH_RE = re.compile(r"【图】路径：`?([^`\n]+?\.(?:png|jpe?g|gif|webp))`?", re.I)
FENCE_RE = re.compile(r"^```")
HEAD_RE = re.compile(r"^(#{1,6})\s+(.*)$")
LIST_RE = re.compile(r"\s*(?:[-*+]|\d+[.)])\s+")
SEP_RE = re.compile(r"^\|?\s*:?-{3,}")


def die(message):
    print(message, file=sys.stderr)
    raise SystemExit(1)


def safe_cleanup(path):
    """清理临时目录；文件过多时跳过，避免触发环境的批量删除保护。"""
    try:
        path = Path(path)
        if not path.exists():
            return
        count = sum(1 for _ in path.rglob("*"))
    except Exception:
        count = 0
    if count > 40:
        return
    shutil.rmtree(path, ignore_errors=True)


class NeedFallback(Exception):
    """本机不支持当前合成路径，交给调用方自动降级。"""


def detect_env():
    import importlib.util
    env = {
        "platform": sys.platform,
        "macos": sys.platform == "darwin",
        "swift": shutil.which("swift") is not None,
        "swiftc": shutil.which("swiftc") is not None,
        "afconvert": shutil.which("afconvert") is not None,
        "sips": shutil.which("sips") is not None,
        "ffmpeg": shutil.which("ffmpeg") is not None,
    }
    try:
        env["edge_tts"] = importlib.util.find_spec("edge_tts") is not None
    except Exception:
        env["edge_tts"] = False
    try:
        env["pyttsx3"] = importlib.util.find_spec("pyttsx3") is not None
    except Exception:
        env["pyttsx3"] = False
    env["espeak"] = shutil.which("espeak-ng") or shutil.which("espeak")
    env["local_tts"] = bool(env["pyttsx3"] or env["espeak"])
    env["ocr"] = env["macos"] and env["swiftc"] and (HERE / "ocr.swift").is_file()
    env["macos_tts"] = env["macos"] and env["swift"] and env["afconvert"] and (HERE / "synth.swift").is_file()
    env["linfei"] = False
    if env["macos_tts"]:
        code = 'import AVFoundation; print(AVSpeechSynthesisVoice.speechVoices().contains { $0.identifier.localizedCaseInsensitiveContains("linfei") } ? "yes" : "no")'
        try:
            proc = subprocess.run(["swift", "-e", code], capture_output=True, text=True, timeout=90)
            env["linfei"] = proc.returncode == 0 and "yes" in proc.stdout
        except Exception:
            pass
    return env


ENGINE_ORDER = ["macos", "edge", "local", "none"]


def engine_available(engine, env):
    return {
        "macos": env["macos_tts"] and env["linfei"],
        "edge": env["edge_tts"],
        "local": env.get("local_tts", False),
        "none": True,
    }[engine]


def choose_engine(pref, env):
    if pref == "auto":
        for engine in ENGINE_ORDER:
            if engine_available(engine, env):
                return engine
        return "none"
    if not engine_available(pref, env):
        die(f"--tts {pref} 在当前环境不可用。先运行 doctor 查看可用路径，或改用 --tts auto / --tts none")
    return pref


def sapi5_voices():
    """列出 Windows SAPI5 可用的本地语音，供 --voice 选择。"""
    voices = []
    try:
        import pyttsx3
        engine = pyttsx3.init()
        for voice in engine.getProperty("voices") or []:
            voices.append({"id": getattr(voice, "id", ""), "name": getattr(voice, "name", "")})
    except Exception:
        pass
    return voices


def pick_local_voice(requested, env):
    """本地语音默认优先 Yaoyao，其次 Huihui，再退回任意中文语音。"""
    if requested:
        return requested
    if not env.get("pyttsx3"):
        return None
    voices = sapi5_voices()
    for keyword in LOCAL_VOICE_PREFERENCE:
        for voice in voices:
            if keyword in (voice["id"] + " " + voice["name"]).lower():
                return voice["id"]
    for voice in voices:
        text = (voice["id"] + " " + voice["name"]).lower()
        if "chinese" in text or "zh-cn" in text or "zh_cn" in text:
            return voice["id"]
    return None


def _pip_install(package, dry_run=False):
    cmd = [sys.executable, "-m", "pip", "install", package]
    shown = " ".join(cmd)
    if dry_run:
        return {"package": package, "command": shown, "executed": False, "ok": None, "status": "dry-run"}
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except Exception as exc:
        return {"package": package, "command": shown, "executed": True, "ok": False, "status": "error", "error": str(exc)}
    tail = ((proc.stdout or "") + (proc.stderr or ""))[-1200:]
    return {
        "package": package,
        "command": shown,
        "executed": True,
        "ok": proc.returncode == 0,
        "status": "ok" if proc.returncode == 0 else "failed",
        "returncode": proc.returncode,
        "output_tail": tail,
    }


def setup_audio(mode, dry_run=False):
    """在 Windows 上准备一条可用的音频路径：online=edge-tts，offline=pyttsx3。"""
    if mode not in ("online", "offline"):
        die("setup-audio 模式只能是 online 或 offline")
    before = detect_env()
    package = "edge-tts" if mode == "online" else "pyttsx3"
    module_key = "edge_tts" if mode == "online" else "pyttsx3"
    tts_flag = "edge" if mode == "online" else "local"
    actions = []
    if before.get(module_key):
        actions.append({"step": "detect", "status": "already_installed", "package": package})
    else:
        actions.append({"step": "install", **_pip_install(package, dry_run)})

    env_after = before
    installed = None
    if not dry_run:
        env_after = detect_env()
        installed = bool(env_after.get(module_key))

    result = {
        "kind": "setup-audio",
        "mode": mode,
        "platform": before["platform"],
        "package": package,
        "actions": actions,
        "installed": installed,
        "recommended_tts": tts_flag,
        "next_command": f'python "<技能目录>\\scripts\\aibook.py" "原文.md" --tts {tts_flag}',
        "env_after": env_after,
        "notes": [],
    }
    if mode == "online":
        result["notes"].append("在线音质优先：需要联网；如全部段落合成失败，构建时会自动降级到 local。")
        if installed is False:
            result["notes"].append("edge-tts 安装或导入失败，可改用 setup-audio offline。")
    else:
        result["notes"].append("完全离线：输出 WAV；检测到 ffmpeg 时自动压成 MP3/M4A。")
        if not env_after.get("ffmpeg"):
            result["notes"].append("当前未检测到 ffmpeg，本次将输出未压缩 WAV。")
        if installed is False:
            result["notes"].append("pyttsx3 安装或导入失败；也可安装 espeak-ng 后使用 --tts local。")
        elif installed:
            result["voices"] = sapi5_voices()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if installed is False:
        raise SystemExit(1)


def duration_fields(seconds, source):
    seconds = max(0.0, float(seconds or 0))
    total = int(round(seconds))
    human = f"{total // 60:02d}:{total % 60:02d}"
    return {
        "duration": round(seconds, 3),
        "duration_seconds": round(seconds, 1),
        "duration_human": human,
        "duration_display": f"{human}（{round(seconds, 1):g} 秒）",
        "duration_source": source,
    }


CHARS_PER_SECOND = 4.6


def estimate_clip(seg):
    return max(0.6, len(seg["speech"]) / CHARS_PER_SECOND)


MP3_BR_V1 = [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320]
MP3_BR_V2 = [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160]
MP3_SR = {3: [44100, 48000, 32000], 2: [22050, 24000, 16000], 0: [11025, 12000, 8000]}


def mp3_duration(data):
    """逐帧读 MPEG Layer III 帧头累加真实时长，不依赖 ffmpeg。"""
    total, i, n = 0.0, 0, len(data)
    while i + 4 <= n:
        if data[i] != 0xFF or (data[i + 1] & 0xE0) != 0xE0:
            i += 1
            continue
        ver, layer = (data[i + 1] >> 3) & 3, (data[i + 1] >> 1) & 3
        br_idx, sr_idx, pad = (data[i + 2] >> 4) & 15, (data[i + 2] >> 2) & 3, (data[i + 2] >> 1) & 1
        if ver == 1 or layer != 1 or br_idx in (0, 15) or sr_idx == 3 or ver not in MP3_SR:
            i += 1
            continue
        sr = MP3_SR[ver][sr_idx]
        br = (MP3_BR_V1 if ver == 3 else MP3_BR_V2)[br_idx] * 1000
        samples = 1152 if ver == 3 else 576
        frame_len = (samples // 8) * br // sr + pad
        if frame_len < 4:
            i += 1
            continue
        total += samples / sr
        i += frame_len
    return total


def synth_macos(segments, tmp, env):
    if not (env["swift"] and env["afconvert"] and (HERE / "synth.swift").is_file()):
        raise NeedFallback("缺少 swift / afconvert / synth.swift")
    notes = []
    proc = subprocess.run(["swift", str(HERE / "synth.swift"), str(tmp / "speeches.json"), str(tmp)], capture_output=True, text=True)
    if proc.returncode not in (0, 3) or "Linfei voice is not installed" in (proc.stderr or ""):
        raise NeedFallback((proc.stderr or "林飞语音不可用").strip().splitlines()[0] if proc.stderr else "林飞语音不可用")
    wav_path = tmp / "all.wav"
    writer = wave.open(str(wav_path), "w")
    writer.setnchannels(1)
    writer.setsampwidth(2)
    writer.setframerate(SR)
    durations = []
    for index, seg in enumerate(segments):
        clip = tmp / f"{seg['id']:04d}.wav"
        if clip.is_file():
            reader = wave.open(str(clip))
            count, frames = reader.getnframes(), reader.readframes(reader.getnframes())
            reader.close()
            durations.append(count / SR)
        else:
            notes.append(f"第 {seg['id']} 段合成失败")
            durations.append(0.4)
            frames = b"\x00\x00" * int(0.4 * SR)
        writer.writeframes(frames)
        if index != len(segments) - 1:
            writer.writeframes(b"\x00\x00" * int(round(GAPS.get(seg["kind"], 0.32) * SR)))
    writer.close()
    staged = tmp / "speech.m4a"
    subprocess.run(
        ["afconvert", "-f", "m4af", "-d", "aac", "-b", "128000", "-s", "0", "-q", "127", "-c", "1", str(wav_path), str(staged)],
        check=True,
    )
    return staged.read_bytes(), durations, notes, "audio/mp4", ".m4a", True


def synth_edge(segments, tmp, voice, rate):
    try:
        import edge_tts
    except ImportError:
        raise NeedFallback("未安装 edge-tts（pip install edge-tts）")

    async def run():
        for seg in segments:
            out = tmp / f"{seg['id']:04d}.mp3"
            if out.is_file() and out.stat().st_size > 1000:
                continue
            try:
                await edge_tts.Communicate(seg["speech"], voice, rate=rate).save(str(out))
            except Exception as exc:
                print(f"edge-tts 第 {seg['id']} 段失败：{exc}", file=sys.stderr)

    asyncio.run(run())
    parts, durations, notes = [], [], []
    for seg in segments:
        clip = tmp / f"{seg['id']:04d}.mp3"
        raw = clip.read_bytes() if clip.is_file() and clip.stat().st_size > 1000 else b""
        if raw:
            measured = mp3_duration(raw)
            durations.append(measured if measured > 0 else estimate_clip(seg))
            parts.append(raw)
        else:
            notes.append(f"第 {seg['id']} 段合成失败")
            durations.append(estimate_clip(seg))
    if not parts:
        raise NeedFallback("edge-tts 未联网或全部段落合成失败")
    return b"".join(parts), durations, notes, "audio/mpeg", ".mp3", False


def resample_pcm(pcm, src_rate, dst_rate, channels=1, width=2):
    """纯标准库把 PCM 归一成 16bit 单声道，不做任何网络或外部编码调用。"""
    from array import array
    if width != 2:
        if width == 1:
            raw = array("B")
            raw.frombytes(pcm)
            pcm = array("h", [(v - 128) << 8 for v in raw]).tobytes()
        elif width == 4:
            raw = array("i")
            raw.frombytes(pcm)
            pcm = array("h", [max(-32768, min(32767, v >> 16)) for v in raw]).tobytes()
        else:
            raise ValueError(f"不支持的采样宽度 {width}")
    vals = array("h")
    vals.frombytes(pcm)
    if channels == 2:
        left, right = vals[0::2], vals[1::2]
        vals = array("h", [(a + b) // 2 for a, b in zip(left, right)])
    elif channels > 2:
        vals = vals[::channels]
    if src_rate == dst_rate or not vals:
        return vals.tobytes()
    ratio = src_rate / dst_rate
    count = int(len(vals) / ratio)
    out = array("h")
    for i in range(count):
        pos = i * ratio
        j = int(pos)
        frac = pos - j
        a = vals[j]
        b = vals[j + 1] if j + 1 < len(vals) else a
        out.append(int(a + (b - a) * frac))
    return out.tobytes()


def assemble_local_wav(segments, tmp):
    import io
    clips = []
    notes = []
    base_rate = None
    for seg in segments:
        path = tmp / f"{seg['id']:04d}.wav"
        if not path.is_file() or path.stat().st_size <= 44:
            notes.append(f"第 {seg['id']} 段合成失败")
            clips.append(None)
            continue
        try:
            with wave.open(str(path)) as reader:
                ch, width, rate = reader.getnchannels(), reader.getsampwidth(), reader.getframerate()
                frames = reader.readframes(reader.getnframes())
            if base_rate is None:
                base_rate = rate
            clips.append(resample_pcm(frames, rate, base_rate, ch, width))
        except Exception as exc:
            notes.append(f"第 {seg['id']} 段音频读取失败（{exc}）")
            clips.append(None)
    if base_rate is None:
        raise NeedFallback("本地 TTS 没有生成任何可用音频片段")
    sr = base_rate
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(sr)
        for index, (seg, frames) in enumerate(zip(segments, clips)):
            writer.writeframes(frames if frames is not None else b"\x00\x00" * int(0.4 * sr))
            if index != len(segments) - 1:
                writer.writeframes(b"\x00\x00" * int(round(GAPS.get(seg["kind"], 0.32) * sr)))
    durations = [len(f) / (2 * sr) if f is not None else 0.4 for f in clips]
    return buffer.getvalue(), durations, notes


def synth_local(segments, tmp, env, voice=None):
    """完全离线的本地语音：pyttsx3（Windows SAPI5 等）或 espeak-ng，输出 wav，ffmpeg 可选压缩。"""
    if env["pyttsx3"]:
        try:
            import pyttsx3
            engine = pyttsx3.init()
        except Exception as exc:
            raise NeedFallback(f"pyttsx3 初始化失败：{exc}")
        local_voice = pick_local_voice(voice, env)
        if local_voice:
            engine.setProperty("voice", local_voice)
        engine.setProperty("rate", 150)
        pending = []
        for seg in segments:
            out = tmp / f"{seg['id']:04d}.wav"
            if out.is_file() and out.stat().st_size > 44:
                continue
            pending.append((seg, out))
            if len(pending) >= 25:
                try:
                    for item_seg, item_out in pending:
                        engine.save_to_file(item_seg["speech"], str(item_out))
                    engine.runAndWait()
                except Exception as exc:
                    print(f"本地 TTS 批次 {pending[0][0]['id']}-{pending[-1][0]['id']} 失败：{exc}", file=sys.stderr)
                pending = []
        if pending:
            try:
                for item_seg, item_out in pending:
                    engine.save_to_file(item_seg["speech"], str(item_out))
                engine.runAndWait()
            except Exception as exc:
                print(f"本地 TTS 批次 {pending[0][0]['id']}-{pending[-1][0]['id']} 失败：{exc}", file=sys.stderr)
    elif env["espeak"]:
        for seg in segments:
            out = tmp / f"{seg['id']:04d}.wav"
            if out.is_file() and out.stat().st_size > 44:
                continue
            try:
                subprocess.run(
                    [env["espeak"], "-w", str(out), "-v", voice or "cmn", "-s", "150", seg["speech"]],
                    capture_output=True, text=True, timeout=120,
                )
            except Exception as exc:
                print(f"espeak 第 {seg['id']} 段失败：{exc}", file=sys.stderr)
    else:
        raise NeedFallback("未安装本地 TTS（pip install pyttsx3 或安装 espeak-ng）")
    audio_bytes, durations, notes = assemble_local_wav(segments, tmp)
    mime, suffix = "audio/wav", ".wav"
    if env["ffmpeg"]:
        src_wav = tmp / "all.wav"
        src_wav.write_bytes(audio_bytes)
        for codec_args, name, out_mime, out_suffix in [
            (["-codec:a", "libmp3lame", "-b:a", "64k"], "speech.mp3", "audio/mpeg", ".mp3"),
            (["-codec:a", "aac", "-b:a", "64k"], "speech.m4a", "audio/mp4", ".m4a"),
        ]:
            target = tmp / name
            proc = subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src_wav), *codec_args, str(target)],
                capture_output=True,
            )
            if proc.returncode == 0 and target.is_file() and target.stat().st_size > 1000:
                audio_bytes, mime, suffix = target.read_bytes(), out_mime, out_suffix
                break
    return audio_bytes, durations, notes, mime, suffix, True


def synth_none(segments):
    return b"", [estimate_clip(seg) for seg in segments], [], None, None, False


def compile_tool(name):
    src = HERE / f"{name}.swift"
    out = HERE / ".build" / name
    out.parent.mkdir(exist_ok=True)
    if not out.exists() or out.stat().st_mtime < src.stat().st_mtime:
        subprocess.run(["swiftc", "-O", "-o", str(out), str(src)], check=True)
    return out


def unescape_md(text):
    parts = re.split(r"(```.*?```)", text, flags=re.S)
    for i, part in enumerate(parts):
        if part.startswith("```"):
            continue
        parts[i] = re.sub(r"\\([\\`*_{}\[\]()#+\-.!|])", r"\1", part)
    return "".join(parts)


def url_path(raw):
    return urllib.parse.unquote(raw.strip().strip("<>").strip())


def split_sentences(text):
    text = text.strip()
    if len(text) <= 180:
        return [text] if text else []
    parts = [p.strip() for p in re.split(r"(?<=[。！？])", text) if p.strip()]
    if len(parts) <= 1:
        return [text]
    out, buf, count = [], "", 0
    for part in parts:
        if buf and (count >= 3 or len(buf) + len(part) > 180):
            out.append(buf.strip())
            buf, count = "", 0
        buf = part if not buf else buf + part
        count += 1
    if buf.strip():
        out.append(buf.strip())
    return out


def chunk_lines(text, max_chars=280, max_lines=8):
    lines = text.splitlines() or [text]
    out, buf = [], []
    for line in lines:
        buf.append(line)
        if len(buf) >= max_lines or sum(len(x) for x in buf) >= max_chars:
            piece = "\n".join(buf).strip()
            if piece:
                out.append(piece)
            buf = []
    if buf:
        piece = "\n".join(buf).strip()
        if piece:
            out.append(piece)
    return out or [text.strip()]


def parse_blocks(text):
    lines = text.splitlines()
    i, blocks = 0, []
    while i < len(lines):
        line = lines[i]
        if FENCE_RE.match(line.strip()):
            i += 1
            buf = []
            while i < len(lines) and not FENCE_RE.match(lines[i].strip()):
                buf.append(lines[i])
                i += 1
            if i < len(lines):
                i += 1
            body = "\n".join(buf).strip("\n")
            if body.strip():
                for piece in chunk_lines(body):
                    blocks.append(("code", piece))
            continue
        stripped = line.strip()
        if not stripped or stripped == "---":
            i += 1
            continue
        head = HEAD_RE.match(stripped)
        if head:
            level = min(len(head.group(1)), 3)
            blocks.append((f"h{level}", head.group(2).strip()))
            i += 1
            continue
        if stripped.startswith("|"):
            while i < len(lines) and lines[i].strip().startswith("|"):
                row = lines[i].strip()
                if not SEP_RE.match(row.replace("|", "").strip()) and not re.match(r"^\|?\s*-{3,}", row):
                    cells = [c.strip() for c in row.strip("|").split("|")]
                    if not all(re.fullmatch(r":?-{3,}:?", c.replace(" ", "")) for c in cells):
                        blocks.append(("table", row))
                i += 1
            continue
        if FIG_RE.search(line) or IMG_RE.search(line):
            blocks.append(("fig", stripped))
            i += 1
            continue
        if LIST_RE.match(line):
            items = []
            while i < len(lines) and lines[i].strip() and (
                LIST_RE.match(lines[i]) or lines[i].startswith((" ", "\t"))
            ):
                items.append(lines[i].rstrip())
                i += 1
            chunk, size = [], 0
            for item in items:
                chunk.append(item)
                size += len(item)
                if len(chunk) >= 3 or size >= 220:
                    blocks.append(("li", "\n".join(chunk).strip()))
                    chunk, size = [], 0
            if chunk:
                blocks.append(("li", "\n".join(chunk).strip()))
            continue
        buf = [line.rstrip()]
        i += 1
        while i < len(lines) and lines[i].strip():
            nxt = lines[i]
            if (
                FENCE_RE.match(nxt.strip())
                or nxt.strip().startswith("|")
                or HEAD_RE.match(nxt.strip())
                or FIG_RE.search(nxt)
                or IMG_RE.search(nxt)
                or LIST_RE.match(nxt)
            ):
                break
            buf.append(nxt.rstrip())
            i += 1
        for piece in split_sentences("\n".join(buf).strip()):
            blocks.append(("p", piece))
    return [(k, t) for k, t in blocks if t.strip()]


def display_of(kind, raw):
    if kind == "fig":
        fig = FIG_RE.search(raw)
        img = IMG_RE.search(raw)
        path = url_path(fig.group(1) if fig else img.group(2))
        lead = FIG_RE.sub("", raw)
        lead = IMG_RE.sub("", lead)
        lead = lead.replace("`", "").strip(" \n-")
        path_line = "【图】路径：" + path
        return f"{lead}\n{path_line}".strip() if lead else path_line
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", raw)
    text = text.replace("`", "")
    text = IMG_RE.sub("", text)
    return text.strip()


def _slash(match):
    left, right = match.group(1), match.group(2)
    if re.search(r"\d", left) or re.search(r"\d", right):
        return f"{left}除以{right}"
    return f"{left}，或{right}"


def oralize(text):
    spoken = text
    def fig_name(match):
        name = Path(url_path(match.group(1))).name
        numbered = re.search(r"image\s*(\d+)", name, re.I)
        if numbered:
            return f"这里有插图，第{numbered.group(1)}号图。"
        return "这里有插图，一张示意图。"
    spoken = FIG_RE.sub(fig_name, spoken)
    def loose_name(match):
        numbered = re.search(r"image\s*(\d+)", match.group(0), re.I)
        return f"第{numbered.group(1)}号图" if numbered else "一张示意图"
    spoken = re.sub(r"(?:图片和附件/)?[^\s`]*image\s*\d+\.png", loose_name, spoken, flags=re.I)
    spoken = spoken.replace("图片和附件/", "图片和附件文件夹")
    spoken = re.sub(r"\s*(?:→|⇒)\s*", "到", spoken)
    spoken = re.sub(r"\s*←\s*", "，", spoken)
    spoken = spoken.replace("×", "乘").replace("÷", "除以").replace("·", "点乘").replace("⋅", "点乘")
    spoken = spoken.replace("√", "平方根").replace("Σ", "求和").replace("σ", "西格玛")
    spoken = spoken.replace("Φ", "斐").replace("⊕", "相加")
    spoken = re.sub(r"(\d+)\s*%", r"百分之\1", spoken)
    spoken = re.sub(r"\^T\b", "的转置", spoken)
    spoken = spoken.replace("^", "的")
    spoken = re.sub(r"([A-Za-z0-9])\s*@\s*([A-Za-z0-9])", r"\1矩阵乘\2", spoken)
    spoken = re.sub(r"@([A-Za-z][\w]*)", r"\1", spoken)
    spoken = spoken.replace("sqrt", "平方根")
    spoken = spoken.replace("−", "减").replace("–", "到").replace("—", "，")
    spoken = spoken.replace("＋", "加")
    spoken = re.sub(r"(?m)^\s*(?:[-*+]|\d+[.)])\s+", "", spoken)
    spoken = re.sub(r"(?<=\d)\s*-\s*(?=\d)", "到", spoken)
    slash = re.compile(r"([A-Za-z0-9\u4e00-\u9fff]+)\s*/\s*([A-Za-z0-9\u4e00-\u9fff]+)")
    for _ in range(6):
        updated = slash.sub(_slash, spoken)
        if updated == spoken:
            break
        spoken = updated
    spoken = re.sub(r"\bmax\s*\(", "取最大值(", spoken, flags=re.I)
    spoken = re.sub(r"\s+#\s*", "。注释，", spoken)
    spoken = re.sub(r"\s*=\s*", "等于", spoken)
    spoken = re.sub(r"(?<=\w)\s*\*\s*(?=\w)", "乘", spoken)
    spoken = re.sub(r"(?<=[\u4e00-\u9fff])\s+-\s+(?=[\u4e00-\u9fff])", "，", spoken)
    spoken = spoken.replace("_", " ")
    spoken = spoken.replace("：", "，").replace("；", "，")
    spoken = re.sub(r"[ \t]{2,}", " ", spoken)
    spoken = spoken.replace("，到，", "到").replace("，或，", "，或")
    spoken = spoken.replace("。，", "。").replace("，，", "，").replace("。。", "。")
    spoken = spoken.strip(" ，。") 
    if spoken and spoken[-1] not in "。！？…":
        spoken += "。"
    return spoken


def first_title(text, fallback):
    for line in text.splitlines():
        head = HEAD_RE.match(line.strip())
        if head:
            return head.group(2).replace("`", "").strip()
    return fallback


def ocr_image(path):
    tool = compile_tool("ocr")
    proc = subprocess.run([str(tool), str(path)], capture_output=True, text=True)
    if proc.returncode != 0:
        return []
    lines, seen = [], None
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line and line != seen:
            lines.append(line)
            seen = line
    return lines


def cmd_reader(src, dest, use_ocr, force, image_prefix="", env=None):
    env = env or detect_env()
    src, dest = src.resolve(), dest.resolve()
    if dest.exists() and not force:
        die(f"已存在，未覆盖：{dest}\n确认要重写就加上 --force")
    raw = unescape_md(src.read_text(encoding="utf-8"))
    found, recognized, missing = [], 0, []
    ocr_on = use_ocr and env["ocr"]

    def replace_image(match):
        nonlocal recognized
        path = url_path(match.group(2))
        found.append(path)
        file_path = (src.parent / path).resolve()
        lines = ocr_image(file_path) if ocr_on and file_path.is_file() else []
        if ocr_on and not file_path.is_file():
            missing.append(path)
        if lines:
            recognized += 1
            body = "\n".join(f"- {line}" for line in lines)
        elif not file_path.is_file():
            body = "（找不到这张图片文件）"
        elif ocr_on:
            body = "（没有识别出文字）"
        else:
            body = "（本机文字识别不可用，原图已嵌入）"
        name = Path(path).name
        ref = image_prefix + path
        return f"【图】路径：`{ref}`\n\n![{name}](<{ref}>)\n\n图中文字：\n\n{body}\n"

    body = IMG_RE.sub(replace_image, raw).strip() + "\n"
    title = first_title(body, src.stem)
    ocr_note = "并用本机文字识别抄出图上的字" if ocr_on else "本机文字识别不可用，仅嵌入原图，未抄录图中文字"
    note = (
        f"# {title}：含图读本\n\n"
        f"读图说明：原文共引用 **{len(found)}** 张图，其中 **{recognized}** 张识别出文字。"
        "图片引用按本文件所在位置改写为相对路径。本文件由本地脚本生成：解开导出转义，在原位置嵌入图片，"
        f"{ocr_note}。正文没有改写。\n\n---\n\n"
    )
    dest.write_text(note + body, encoding="utf-8")
    return {
        "output": str(dest),
        "images": len(found),
        "recognized": recognized,
        "ocr_available": ocr_on,
        "ocr_skipped": use_ocr and not env["ocr"],
        "missing": missing,
        "reused": False,
    }


def build_segments(text):
    segments = []
    for kind, raw in parse_blocks(text):
        shown = display_of(kind, raw)
        if not shown.strip():
            continue
        spoken = oralize(shown)
        if not spoken.strip():
            continue
        segments.append({
            "id": len(segments),
            "kind": kind,
            "display": shown,
            "speech": spoken,
            "source": raw,
        })
    return segments


def cmd_audio(src, out_dir, force, max_segments, env, pref="auto", voice=None, rate="-10%"):
    src, out_dir = src.resolve(), out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    text = src.read_text(encoding="utf-8")
    segments = build_segments(text)
    if max_segments:
        segments = segments[:max_segments]
    if not segments:
        die("没有可朗读的段落")
    tmp = out_dir / "_tmp"
    speeches = [{"id": s["id"], "speech": s["speech"]} for s in segments]
    speech_path = tmp / "speeches.json"
    fresh = json.dumps(speeches, ensure_ascii=False)
    keep = tmp.exists() and speech_path.is_file() and speech_path.read_text(encoding="utf-8") == fresh
    if tmp.exists() and not keep:
        safe_cleanup(tmp)
    tmp.mkdir(parents=True, exist_ok=True)
    if not keep:
        speech_path.write_text(fresh, encoding="utf-8")

    edge_voice = voice or "zh-CN-XiaoxiaoNeural"
    engine = choose_engine(pref, env)
    fallbacks = []
    while True:
        try:
            if engine == "macos":
                audio_bytes, durations, notes, mime, suffix, gaps_applied = synth_macos(segments, tmp, env)
                voice_id, voice_label = "Linfei", "林飞（macOS 系统自然语音，zh_CN，普通话女声）"
                speech_rate = 0.45
            elif engine == "edge":
                audio_bytes, durations, notes, mime, suffix, gaps_applied = synth_edge(segments, tmp, edge_voice, rate)
                voice_id = edge_voice
                voice_label = f"{edge_voice}（edge-tts 在线语音）"
                speech_rate = rate
            elif engine == "local":
                local_voice = pick_local_voice(voice, env)
                audio_bytes, durations, notes, mime, suffix, gaps_applied = synth_local(segments, tmp, env, local_voice)
                voice_id = local_voice or ("系统默认语音（pyttsx3）" if env["pyttsx3"] else "cmn（espeak 本地语音）")
                voice_label = f"{voice_id}（本地离线 TTS）"
                speech_rate = 150
            else:
                audio_bytes, durations, notes, mime, suffix, gaps_applied = synth_none(segments)
                voice_id, voice_label, speech_rate = "none", "未合成语音（本机无可用 TTS）", None
            break
        except NeedFallback as exc:
            fallbacks.append({"engine": engine, "reason": str(exc)})
            if pref != "auto":
                die(f"--tts {engine} 不可用：{exc}；改用 --tts auto 或 --tts none")
            order = ["macos", "edge", "none"]
            nxt = ENGINE_ORDER[min(ENGINE_ORDER.index(engine) + 1, len(ENGINE_ORDER) - 1)]
            while nxt != "none" and not engine_available(nxt, env):
                nxt = ENGINE_ORDER[min(ENGINE_ORDER.index(nxt) + 1, len(ENGINE_ORDER) - 1)]
            engine = nxt
            print(f"合成路径 {fallbacks[-1]['engine']} 降级到 {engine}：{fallbacks[-1]['reason']}", file=sys.stderr)

    audio_name = f"朗读{suffix}" if suffix else None
    audio_path = out_dir / audio_name if audio_name else None
    if audio_path and audio_path.exists() and not force:
        die(f"已存在，未覆盖：{audio_path}\n确认要重录就加上 --force")
    if audio_bytes:
        audio_path.write_bytes(audio_bytes)

    clock = 0.0
    for index, seg in enumerate(segments):
        seg["start"] = round(clock, 3)
        clock += durations[index]
        seg["end"] = round(clock, 3)
        if index != len(segments) - 1 and gaps_applied:
            clock += GAPS.get(seg["kind"], 0.32)
    measured = engine != "none"
    fields = duration_fields(clock, "measured" if measured else "estimated")
    title = first_title(text, src.stem)
    timeline = {
        "title": title,
        "source": str(src),
        "source_sha256": hashlib.sha256(src.read_bytes()).hexdigest(),
        "engine": engine,
        "voice": voice_id,
        "voice_label": voice_label,
        "speech_rate": speech_rate,
        "gap_seconds": GAPS if gaps_applied else {},
        "gaps_applied": gaps_applied,
        "audio": audio_name,
        "audio_mime": mime,
        "audio_available": bool(audio_bytes),
        "duration": fields["duration"],
        "duration_display": fields["duration_display"],
        "duration_source": fields["duration_source"],
        "duration_basis": "音频帧实测" if measured else f"按 {CHARS_PER_SECOND} 字/秒估算，未经音频验证",
        "segment_count": len(segments),
        "failed_segments": len(notes),
        "notes": notes,
        "fallbacks": fallbacks,
        "segments": segments,
    }
    timeline_path = out_dir / "时间轴.json"
    timeline_path.write_text(json.dumps(timeline, ensure_ascii=False, indent=2), encoding="utf-8")
    safe_cleanup(tmp)
    return {
        "audio": str(audio_path) if audio_path else None,
        "m4a": str(audio_path) if audio_path else None,
        "timeline": str(timeline_path),
        "engine": engine,
        "voice": voice_id,
        "voice_label": voice_label,
        "audio_mime": mime,
        "audio_available": bool(audio_bytes),
        "duration": fields["duration"],
        "duration_human": fields["duration_human"],
        "duration_display": fields["duration_display"],
        "duration_seconds": fields["duration_seconds"],
        "duration_source": fields["duration_source"],
        "duration_basis": timeline["duration_basis"],
        "segments": len(segments),
        "failed_segments": len(notes),
        "notes": notes,
        "fallbacks": fallbacks,
        "reused": False,
    }


IPAD_FIG_RE = FIG_PATH_RE
IPAD_CSS = """
  @supports (height: 100dvh) {
    html, body, .layout { height: 100dvh; }
  }
  .text { min-height: 0; -webkit-overflow-scrolling: touch; }
  .fig-img { min-height: 64px; }
  @media (max-width: 980px) {
    .layout { flex-direction: column; }
    .player { width: auto; max-height: 38vh; }
    .text { padding: 16px 16px 48px; }
  }
"""
IPHONE_CSS = """
  html { -webkit-text-size-adjust: 100%; }
  html, body, .layout { height: 100%; }
  @supports (height: 100dvh) {
    html, body, .layout { height: 100dvh; }
  }
  .layout { flex-direction: column; }
  .text {
    order: 0;
    flex: 1 1 auto;
    min-height: 0;
    width: 100%;
    padding: 12px max(16px, calc((100% - 40rem) / 2)) 28px;
  }
  .player {
    order: 1;
    width: 100%;
    flex: 0 0 auto;
    max-height: 40vh;
    gap: 8px;
    padding: 8px 12px calc(8px + env(safe-area-inset-bottom));
  }
  .player h1, .player > p.meta, .hint, label.meta { display: none; }
  .chapter {
    display: flex;
    gap: 8px;
    align-items: baseline;
    min-height: 0;
    padding: 0;
    background: transparent;
    font-size: 13px;
  }
  .chapter span { margin: 0; flex: none; }
  #chapter { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .status { font-size: 12px; }
  .row { gap: 6px; }
  button, select { min-height: 44px; font-size: 16px; }
  .row button { flex: 1; min-width: 0; padding: 10px 4px; }
  audio { margin: 0; height: 36px; }
  .seg { font-size: 17px; line-height: 1.7; padding: 10px 12px; }
  .seg.h1 { font-size: 22px; margin-top: 18px; }
  .seg.h2 { font-size: 19px; margin-top: 16px; }
  .seg.h3 { font-size: 17px; margin-top: 12px; }
  .seg.code, .seg.table { font-size: 12px; overflow-x: auto; word-break: normal; }
  .fig-img { max-width: 100%; }
"""
IPAD_BIND = """  document.querySelectorAll("#text > .seg").forEach(function (el, i) {
    nodes.push(el);
    el.addEventListener("click", function () { playAt(i); });
  });
  segments.forEach(function (seg, i) {
    if (seg.kind === "h1" || seg.kind === "h2") {
      var opt = document.createElement("option");
      opt.value = String(i);
      opt.textContent = (seg.kind === "h2" ? "　" : "") + seg.text.replace(/\\s+/g, " ").slice(0, 42);
      jump.appendChild(opt);
    }
  });

"""
IPAD_HELPER = r'''
<script>
window.__ab = { parts: [], figs: {}, audioN: 0, audioTotal: __AUDIO_TOTAL__ };
window.__abAudio = function (id) {
  var el = document.getElementById(id);
  var b64 = el.textContent;
  el.textContent = "";
  var bin = atob(b64);
  var arr = new Uint8Array(bin.length);
  for (var j = 0; j < bin.length; j++) arr[j] = bin.charCodeAt(j);
  window.__ab.parts.push(arr);
  window.__ab.audioN++;
  var status = document.getElementById("status");
  var n = window.__ab.audioN;
  if (status && status.textContent.indexOf("段") < 0 && (n <= 2 || (n & 7) === 0 || n === window.__ab.audioTotal)) {
    status.textContent = "正文可以直接看 · 音频装入 " + Math.floor(100 * n / window.__ab.audioTotal) + "%";
  }
};
window.__abFig = function (id, name) {
  var el = document.getElementById(id);
  window.__ab.figs[name] = "data:" + el.getAttribute("data-mime") + ";base64," + el.textContent;
  el.textContent = "";
  window.__abShowFigs();
};
window.__abShowFigs = function () {
  var imgs = document.querySelectorAll("img.fig-img");
  var limit = window.innerHeight + 600;
  for (var i = 0; i < imgs.length; i++) {
    var img = imgs[i];
    if (img.getAttribute("src")) continue;
    var url = window.__ab.figs[img.getAttribute("data-name")];
    if (!url) continue;
    var rect = img.getBoundingClientRect();
    if (rect.top < limit && rect.bottom > -600) {
      img.src = url;
      delete window.__ab.figs[img.getAttribute("data-name")];
    }
  }
};
document.getElementById("text").addEventListener("scroll", window.__abShowFigs, { passive: true });
window.addEventListener("resize", window.__abShowFigs);
</script>
'''
IPAD_FINISH = r'''
<script>
(function () {
  var audio = document.getElementById("audio");
  var status = document.getElementById("status");
  try {
    audio.src = URL.createObjectURL(new Blob(window.__ab.parts, { type: "__AUDIO_MIME__" }));
  } catch (err) {
    status.textContent = "音频没有装好，请重新打开这一页";
    return;
  }
  window.__ab.parts = [];
  window.__abShowFigs();
  function ready() {
    if (status.textContent.indexOf("段") < 0) status.textContent = "准备就绪";
  }
  audio.addEventListener("loadedmetadata", ready);
  audio.addEventListener("error", function () {
    status.textContent = "音频没有装好，请重新打开这一页";
  });
})();
</script>
'''
NO_AUDIO_FINISH = r'''
<script>
(function () {
  var status = document.getElementById("status");
  if (status) status.textContent = "本机未合成语音，正文可直接阅读";
  var audio = document.getElementById("audio");
  if (audio) audio.style.display = "none";
  window.__abShowFigs();
})();
</script>
'''


PROFILES = {
    "computer": {
        "meta": "电脑单文件 · 林飞自然语音 · 双击这一个文件就能看、能听",
        "compress": True,
        "phone": False,
        "css": "",
        "open": "在 Mac 上双击这一个 html。正文先出现，等左上角变成「准备就绪」后再播放。",
    },
    "ipad": {
        "meta": "iPad 单文件 · 林飞自然语音 · 用 Documents 打开",
        "compress": True,
        "phone": False,
        "css": "",
        "open": "把这一个 html 拷到 iPad，用 Documents（Readdle）打开。不要用「文件」的预览，共享里也没有 Safari。正文会先出现，等「准备就绪」后再播放。",
    },
    "iphone": {
        "meta": "iPhone 单文件 · 林飞自然语音 · 用 Documents 打开",
        "compress": True,
        "phone": True,
        "css": IPHONE_CSS,
        "open": "把这一个 html 拷到 iPhone，用 Documents（Readdle）打开。不要用「文件」的预览。正文在上方，播放条在底部。等「准备就绪」后再播放。",
    },
}


def render_page(timeline):
    payload = {
        "title": timeline["title"],
        "voice": timeline.get("voice") or "none",
        "voice_label": timeline.get("voice_label") or "未标注语音",
        "rate": str(timeline.get("speech_rate") or "默认"),
        "duration": timeline["duration"],
        "duration_display": timeline.get("duration_display") or "",
        "segments": [
            {"id": s["id"], "kind": s["kind"], "start": s["start"], "end": s["end"], "text": s["display"]}
            for s in timeline["segments"]
        ],
    }
    page = (HERE / "player.html").read_text(encoding="utf-8")
    page = page.replace("__TITLE__", html.escape(str(timeline["title"])))
    page = page.replace("__META__", "__PAGE_META__")
    blob = json.dumps(payload, ensure_ascii=False, separators=(", ", ": ")).replace("<", "\\u003c")
    return page.replace("__DATA__", blob)


def profile_meta(profile, timeline):
    base = PROFILES[profile]["meta"]
    if not timeline.get("audio_available", True):
        return re.sub(r"林飞自然语音", lambda _m: "无音频", base).replace("能看、能听", "看正文")
    label = timeline.get("voice_label") or "未标注语音"
    if "林飞自然语音" in label:
        return base
    return re.sub(r"林飞自然语音", lambda _m: label, base)


def image_mime(name):
    ext = Path(name).suffix.lower()
    return {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".webp": "image/webp",
    }.get(ext, "application/octet-stream")


def run_checked(cmd):
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        die(detail or "命令失败：" + " ".join(cmd))


def ipad_segment_html(seg, index):
    kind = seg.get("kind") or "p"
    if kind not in GAPS:
        kind = "p"
    chunks = [
        f'<div class="seg {kind}" data-i="{index}">',
        f"<span>{html.escape(seg.get('text') or '')}</span>",
        '<span class="mark"></span>',
    ]
    for name in IPAD_FIG_RE.findall(seg.get("text") or ""):
        safe = html.escape(name, quote=True)
        chunks.append(f'<img class="fig-img" alt="{safe}" data-name="{safe}">')
    chunks.append("</div>\n")
    return "".join(chunks)


def write_b64_chunks(handle, prefix, payload, chunk_chars, call):
    encoded = base64.b64encode(payload).decode("ascii")
    count = 0
    for start in range(0, len(encoded), chunk_chars):
        piece = encoded[start:start + chunk_chars]
        ident = f"{prefix}{count}"
        handle.write(f'<script type="text/plain" id="{ident}">{piece}</script>')
        handle.write(f"<script>{call(ident)}</script>\n")
        count += 1
    return count


def figure_names(segments):
    names, seen = [], set()
    for seg in segments:
        for name in IPAD_FIG_RE.findall(seg.get("text") or seg.get("display") or ""):
            if name not in seen:
                seen.add(name)
                names.append(name)
    return names


def prepare_single_page(page_text, segments, meta, extra_css="", phone=False):
    bind = re.search(r"^[ \t]*segments\.forEach\(function \(seg, i\) \{\n", page_text, re.M)
    index = re.search(r"^[ \t]*function indexAt\(t\) \{\n", page_text, re.M)
    if not bind or not index or index.start() < bind.start():
        die("朗读页脚本和技能预期不一致，没有写出 html")
    text = page_text[:bind.start()] + IPAD_BIND + page_text[index.start():]
    article = "".join(ipad_segment_html(seg, i) for i, seg in enumerate(segments))
    main = '<main class="text" id="text"></main>'
    if main not in text or "</style>" not in text or "</body>" not in text:
        die("朗读页结构不完整")
    text = text.replace(main, '<main class="text" id="text">\n' + article + "</main>", 1)
    text = text.replace("</style>", IPAD_CSS + extra_css + "</style>", 1)
    if phone:
        text = text.replace(
            'content="width=device-width, initial-scale=1"',
            'content="width=device-width, initial-scale=1, viewport-fit=cover"',
            1,
        )
        text = text.replace(
            "点某一段，从那段开头接着听。暂停后，高亮停在刚读到的地方。",
            "点某一段就从那里听。",
            1,
        )
    text = text.replace(' src="朗读.m4a"', "", 1)
    text = text.replace('preload="metadata"', 'preload="none"', 1)
    text = text.replace('<audio id="audio"', '<audio id="audio" playsinline', 1)
    text = text.replace(">准备就绪<", ">正文可以直接看，音频装入后就能听<", 1)
    text = text.replace("__PAGE_META__", html.escape(meta), 1)
    return text


def load_media(audio_path, image_dir, names, compress, env):
    if compress:
        compress_audio = audio_path is not None and env["afconvert"] and audio_path.suffix.lower() == ".m4a"
        print("正在压缩音频和图片…" if compress_audio else "正在处理图片…", file=sys.stderr)
    tmp = Path(tempfile.mkdtemp(prefix="aibook-ipad-"))
    try:
        audio_bytes = audio_path.read_bytes() if audio_path is not None else b""
        if audio_path is not None and compress and env["afconvert"] and audio_path.suffix.lower() == ".m4a":
            speech = tmp / "speech.m4a"
            run_checked(["afconvert", "-f", "m4af", "-d", "aac", "-b", "64000", "-q", "127", "-s", "0", "-c", "1", str(audio_path), str(speech)])
            audio_bytes = speech.read_bytes()
        images = []
        for index, name in enumerate(names):
            source = image_dir / name
            if compress and env["sips"]:
                target = tmp / f"{index:03d}.jpg"
                run_checked(["sips", "-s", "format", "jpeg", "-s", "formatOptions", "62", "-Z", "1200", str(source), "--out", str(target)])
                images.append((name, target.read_bytes(), "image/jpeg"))
            else:
                images.append((name, source.read_bytes(), image_mime(name)))
        return audio_bytes, images
    finally:
        safe_cleanup(tmp)


def write_single_html(page_text, audio_bytes, images, dest, audio_mime=None):
    head, tail = page_text.rsplit("</body>", 1)
    chunk_chars = 96 * 1024
    audio_chunks = ((len(audio_bytes) + 2) // 3 * 4 + chunk_chars - 1) // chunk_chars
    building = dest.with_name(dest.name + ".building")
    dest.parent.mkdir(parents=True, exist_ok=True)
    finish = IPAD_FINISH.replace("__AUDIO_MIME__", audio_mime or "audio/mpeg") if audio_mime else NO_AUDIO_FINISH
    try:
        with building.open("w", encoding="utf-8") as handle:
            handle.write(head)
            handle.write(IPAD_HELPER.replace("__AUDIO_TOTAL__", str(max(audio_chunks, 1))))
            for index, (name, raw, mime) in enumerate(images):
                ident = f"fig{index}"
                encoded = base64.b64encode(raw).decode("ascii")
                handle.write(f'<script type="text/plain" id="{ident}" data-mime="{mime}">{encoded}</script>')
                handle.write(f"<script>__abFig({json.dumps(ident)}, {json.dumps(name, ensure_ascii=False)})</script>\n")
            write_b64_chunks(handle, "a", audio_bytes, chunk_chars, lambda ident: f"__abAudio({json.dumps(ident)})")
            handle.write(finish)
            handle.write("</body>")
            handle.write(tail)
        building.replace(dest)
    finally:
        if building.exists():
            building.unlink()


def pack_html(timeline, audio_path, image_dir, dest, profile, cache=None, env=None):
    env = env or detect_env()
    profile_info = PROFILES[profile]
    segments = [
        {"kind": s["kind"], "text": s["display"]}
        for s in timeline["segments"]
    ]
    names = figure_names(segments)
    missing = [name for name in names if not (image_dir / name).is_file()]
    if missing:
        die("找不到这些图片：" + "、".join(missing))
    page = prepare_single_page(
        render_page(timeline),
        segments,
        profile_meta(profile, timeline),
        extra_css=profile_info.get("css") or "",
        phone=profile_info.get("phone", False),
    )
    cache_key = "compressed" if profile_info["compress"] else "original"
    if cache is not None and cache_key in cache:
        audio_bytes, images = cache[cache_key]
    else:
        audio_bytes, images = load_media(audio_path, image_dir, names, profile_info["compress"], env)
        if cache is not None:
            cache[cache_key] = (audio_bytes, images)
    write_single_html(page, audio_bytes, images, dest, timeline.get("audio_mime"))
    return {
        "output": str(dest),
        "bytes": dest.stat().st_size,
        "images": len(names),
        "audio_mime": timeline.get("audio_mime"),
        "open": profile_info["open"] if timeline.get("audio_mime") else "本页不含音频，正文可直接阅读（本机无可用 TTS 时的预期降级）",
    }


def cmd_build(src, force, use_ocr, max_segments, out_dir=None, basename=None, tts="auto", voice=None, rate="-10%"):
    src = src.resolve()
    if not src.is_file():
        die(f"找不到原文：{src}")
    env = detect_env()
    book = src.parent
    dest_dir = Path(out_dir).expanduser().resolve() if out_dir else book
    dest_dir.mkdir(parents=True, exist_ok=True)
    rel = os.path.relpath(book, dest_dir)
    image_prefix = "" if rel == "." else rel.replace(os.sep, "/") + "/"
    stem = basename or src.stem
    reader_path = dest_dir / f"{stem}-含图读本.md"
    computer_path = dest_dir / f"{stem}mac朗读.html"
    ipad_path = dest_dir / f"{stem}ipad朗读.html"
    iphone_path = dest_dir / f"{stem}iphone朗读.html"
    audio_sub = dest_dir / "朗读"
    timeline_path = audio_sub / "时间轴.json"
    products = [reader_path, computer_path, ipad_path, iphone_path]
    if all(path.exists() for path in products) and not force:
        die("已存在，未覆盖：\n" + "\n".join(str(path) for path in products) + "\n确认要重做就加上 --force")
    if force or not reader_path.exists():
        reader = cmd_reader(src, reader_path, use_ocr, True, image_prefix, env)
    else:
        reader = {
            "output": str(reader_path),
            "images": len(FIG_PATH_RE.findall(reader_path.read_text(encoding="utf-8"))),
            "recognized": None,
            "ocr_available": env["ocr"] and use_ocr,
            "missing": [],
            "reused": True,
        }
    need_audio = force or not timeline_path.exists()
    if not need_audio:
        cached = json.loads(timeline_path.read_text(encoding="utf-8"))
        cached_audio = audio_sub / cached["audio"] if cached.get("audio") else None
        if cached.get("audio_available") and (cached_audio is None or not cached_audio.is_file()):
            need_audio = True
    if need_audio:
        audio = cmd_audio(reader_path, audio_sub, True, max_segments, env, tts, voice, rate)
    else:
        audio = {
            "audio": str(cached_audio) if cached_audio else None,
            "m4a": str(cached_audio) if cached_audio else None,
            "timeline": str(timeline_path),
            "engine": cached.get("engine"),
            "voice": cached.get("voice"),
            "voice_label": cached.get("voice_label"),
            "audio_mime": cached.get("audio_mime"),
            "audio_available": bool(cached.get("audio_available")),
            "duration": cached.get("duration"),
            "duration_human": (cached.get("duration_display") or "").split("（")[0],
            "duration_display": cached.get("duration_display"),
            "duration_seconds": round(float(cached.get("duration") or 0), 1),
            "duration_source": cached.get("duration_source"),
            "duration_basis": cached.get("duration_basis"),
            "segments": cached.get("segment_count", len(cached.get("segments") or [])),
            "failed_segments": cached.get("failed_segments", len(cached.get("notes") or [])),
            "notes": cached.get("notes") or [],
            "fallbacks": cached.get("fallbacks") or [],
            "reused": True,
        }
    timeline = json.loads(timeline_path.read_text(encoding="utf-8"))
    audio_file = audio_sub / timeline["audio"] if timeline.get("audio") else None
    cache = {}
    computer = {"output": str(computer_path), "reused": True} if computer_path.exists() and not force else pack_html(timeline, audio_file, dest_dir, computer_path, "computer", cache, env)
    ipad = {"output": str(ipad_path), "reused": True} if ipad_path.exists() and not force else pack_html(timeline, audio_file, dest_dir, ipad_path, "ipad", cache, env)
    iphone = {"output": str(iphone_path), "reused": True} if iphone_path.exists() and not force else pack_html(timeline, audio_file, dest_dir, iphone_path, "iphone", cache, env)
    summary = {
        "out_dir": str(dest_dir),
        "outputs": [str(p) for p in products] + [str(timeline_path)] + ([str(audio_file)] if audio_file else []),
        "images": reader["images"],
        "recognized": reader["recognized"],
        "ocr_available": reader.get("ocr_available"),
        "engine": audio["engine"],
        "voice": audio["voice"],
        "voice_label": audio["voice_label"],
        "audio_available": audio["audio_available"],
        "duration": audio["duration"],
        "duration_display": audio["duration_display"],
        "duration_source": audio["duration_source"],
        "duration_basis": audio["duration_basis"],
        "segment_count": audio["segments"],
        "failed_segments": audio["failed_segments"],
        "notes": audio["notes"],
        "reply_hint": (
            "用 duration_display 报时长（mm:ss 加秒数）；duration_source 为 estimated 时必须注明『估算，未经音频验证』；"
            "语音用 voice_label；段数和失败段分别用 segment_count 与 failed_segments/notes；"
            "OCR 不可用时说明只嵌原图未抄图中文字；不要把脚本源码贴进对话。"
        ),
    }
    result = {
        "kind": "build",
        "source": str(src),
        "out_dir": str(dest_dir),
        "environment": {
            "platform": env["platform"],
            "ocr": env["ocr"],
            "macos_tts": env["macos_tts"] and env["linfei"],
            "edge_tts": env["edge_tts"],
            "afconvert": env["afconvert"],
            "sips": env["sips"],
            "engine": audio["engine"],
            "fallbacks": audio["fallbacks"],
        },
        "reader": reader,
        "audio": audio,
        "computer_html": computer,
        "ipad_html": ipad,
        "iphone_html": iphone,
        "summary": summary,
    }
    print(json.dumps(result, ensure_ascii=False))


def self_test():
    samples = {
        "softmax": oralize("y = softmax(x)"),
        "slash": oralize("RNN/LSTM 和 ReLU/Leaky"),
        "div": oralize("12/8"),
        "at": oralize("Q@K^T"),
        "fig": oralize("【图】路径：图片和附件/image 6.png"),
        "hash": oralize("【图】路径：图片和附件/AbCdEf012345.png"),
        "apostrophe": oralize("didn't"),
        "arrow": oralize("输入层 → 处理层"),
    }
    checks = [
        ("softmax", "取最大值" not in samples["softmax"] and "softmax" in samples["softmax"].lower()),
        ("slash", "或" in samples["slash"] and "除以" not in samples["slash"]),
        ("div", "除以" in samples["div"]),
        ("at", "矩阵乘" in samples["at"] and "转置" in samples["at"]),
        ("fig", "第6号图" in samples["fig"]),
        ("hash", "示意图" in samples["hash"]),
        ("apostrophe", "didn't" in samples["apostrophe"]),
        ("arrow", "输入层到处理层" in samples["arrow"]),
        ("range", "减" not in oralize("从 0-1 到实战") and "0到1" in oralize("从 0-1 到实战")),
    ]
    bad = [name for name, ok in checks if not ok]
    if bad:
        print(json.dumps({"ok": False, "bad": bad, "samples": samples}, ensure_ascii=False))
        raise SystemExit(1)
    blocks = parse_blocks("# 标题\n\n一段。另一段。\n\n- 甲\n- 乙\n\n![a](图片和附件/image%206.png)\n")
    kinds = [k for k, _ in blocks]
    if kinds[0] != "h1" or "fig" not in kinds:
        print(json.dumps({"ok": False, "kinds": kinds}, ensure_ascii=False))
        raise SystemExit(1)
    timeline = {
        "title": "试一试",
        "duration": 1.2,
        "segments": [
            {"id": 0, "kind": "h1", "start": 0, "end": 1.2, "display": "试一试"},
            {"id": 1, "kind": "fig", "start": 1.2, "end": 1.2, "display": "【图】路径：图片和附件/image 6.png"},
        ],
    }
    page = prepare_single_page(render_page(timeline), [{"kind": "h1", "text": "试一试"}, {"kind": "fig", "text": "【图】路径：图片和附件/image 6.png"}], PROFILES["computer"]["meta"])
    head = page.split("window.__ab", 1)[0]
    if "试一试" not in head or "image 6.png" not in head or 'src="朗读.m4a"' in page:
        print(json.dumps({"ok": False, "pack": "single page text is not in front"}, ensure_ascii=False))
        raise SystemExit(1)
    phone = prepare_single_page(
        render_page(timeline),
        [{"kind": "h1", "text": "试一试"}, {"kind": "fig", "text": "【图】路径：图片和附件/image 6.png"}],
        PROFILES["iphone"]["meta"],
        extra_css=IPHONE_CSS,
        phone=True,
    )
    if "safe-area-inset-bottom" not in phone or "order: 1" not in phone or "viewport-fit=cover" not in phone:
        print(json.dumps({"ok": False, "pack": "iphone layout missing"}, ensure_ascii=False))
        raise SystemExit(1)
    extra = []
    fields = duration_fields(754.2, "estimated")
    if fields["duration_human"] != "12:34" or "754.2 秒" not in fields["duration_display"]:
        extra.append("duration_fields")
    fake = b"\xff\xfb\x90\x64" + b"\x00" * 413
    if abs(mp3_duration(fake) - 1152 / 44100) > 0.001:
        extra.append("mp3_duration")
    env = {"macos_tts": True, "linfei": True, "edge_tts": False, "local_tts": False}
    if choose_engine("auto", env) != "macos":
        extra.append("choose_engine auto macos")
    env = {"macos_tts": False, "linfei": False, "edge_tts": True, "local_tts": True}
    if choose_engine("auto", env) != "edge":
        extra.append("choose_engine auto edge")
    env = {"macos_tts": False, "linfei": False, "edge_tts": False, "local_tts": True}
    if choose_engine("auto", env) != "local":
        extra.append("choose_engine auto local")
    env = {"macos_tts": False, "linfei": False, "edge_tts": False, "local_tts": False}
    if choose_engine("auto", env) != "none":
        extra.append("choose_engine auto none")
    from array import array
    pcm_samples = array("h", [i % 1000 for i in range(1000)])
    if abs(len(resample_pcm(pcm_samples.tobytes(), 22050, 44100)) / 2 - 2000) > 4:
        extra.append("resample_pcm")
    with tempfile.TemporaryDirectory(prefix="aibook-test-") as td:
        tmpd = Path(td)
        for index in range(2):
            with wave.open(str(tmpd / f"{index:04d}.wav"), "wb") as writer:
                writer.setnchannels(1)
                writer.setsampwidth(2)
                writer.setframerate(22050)
                writer.writeframes(pcm_samples.tobytes())
        segs = [{"id": 0, "kind": "h1", "speech": "a"}, {"id": 1, "kind": "p", "speech": "b"}]
        wav_bytes, durs, notes = assemble_local_wav(segs, tmpd)
        if not wav_bytes.startswith(b"RIFF") or notes or abs(durs[0] - 1000 / 22050) > 0.001:
            extra.append("assemble_local_wav")
    if "edge-tts" not in profile_meta("computer", {"voice_label": "晓晓（edge-tts 在线语音）"}):
        extra.append("profile_meta")
    timeline["voice_label"] = "晓晓（edge-tts 在线语音）"
    dynamic = prepare_single_page(render_page(timeline), [{"kind": "h1", "text": "试一试"}], profile_meta("computer", timeline))
    if "__PAGE_META__" in dynamic or "edge-tts" not in dynamic:
        extra.append("page meta")
    if extra:
        print(json.dumps({"ok": False, "bad": extra, "samples": samples}, ensure_ascii=False))
        raise SystemExit(1)
    print(json.dumps({"ok": True, "samples": samples, "cross_platform_checks": ["duration_fields", "mp3_duration", "choose_engine", "profile_meta", "page meta", "resample_pcm", "assemble_local_wav"]}, ensure_ascii=False))


def doctor():
    env = detect_env()
    engine = choose_engine("auto", env)
    result = {
        "kind": "doctor",
        "platform": env["platform"],
        "capabilities": env,
        "selected_engine": engine,
        "engines": {
            "macos": "macOS 原生 Linfei + afconvert（m4a）" if env["macos_tts"] and env["linfei"] else "不可用",
            "edge": "edge-tts 在线语音（mp3，需要联网）" if env["edge_tts"] else "不可用（运行 setup-audio online）",
            "local": "pyttsx3 / espeak-ng 完全离线本地语音（wav，有 ffmpeg 时压成 mp3 或 m4a）" if env["local_tts"] else "不可用（运行 setup-audio offline）",
            "none": "无音频降级（时间轴按字数估算时长，正文仍可读）",
        },
        "hint": "用 --tts auto 自动选择；Windows 下先 setup-audio online（在线音质）或 setup-audio offline（完全离线）；"
                "用 --tts none 主动降级；用 --out-dir 指定产物目录。"
                " duration_display 恒为 mm:ss 加秒数，estimated 表示未经音频验证。",
    }
    if env["platform"] == "win32":
        result["windows_audio_plan"] = {
            "online_quality": {
                "setup": "python <技能目录>\\scripts\\aibook.py setup-audio online",
                "tts_flag": "edge",
                "output": "朗读.mp3",
                "requirement": "需要联网；音质最好",
            },
            "fully_offline": {
                "setup": "python <技能目录>\\scripts\\aibook.py setup-audio offline",
                "tts_flag": "local",
                "output": "朗读.wav（有 ffmpeg 时转 mp3/m4a）",
                "requirement": "完全离线；使用 Windows SAPI5 本地语音",
            },
            "recommended_next_step": (
                "当前已有可用音频引擎，可直接用 --tts auto 生成。"
                if engine != "none" else
                "当前无任何音频引擎：先询问用户选在线音质还是完全离线，再运行对应 setup-audio 命令，不要直接输出无音频版本。"
            ),
        }
        if env.get("pyttsx3"):
            result["sapi5_voices"] = sapi5_voices()
    print(json.dumps(result, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description="从一份原文一次生成含图读本、音频、时间轴和三个单文件朗读页")
    parser.add_argument("markdown", nargs="?", help="原文 Markdown 路径；或 self-test / doctor / setup-audio")
    parser.add_argument("audio_mode", nargs="?", help="setup-audio 模式：online（在线音质）或 offline（完全离线）")
    parser.add_argument("--out-dir", help="产物目录，默认写在原文旁边")
    parser.add_argument("--basename", help="产物文件名前缀，默认取原文件名")
    parser.add_argument("--tts", choices=["auto", "macos", "edge", "local", "none"], default="auto", help="语音引擎，auto 会按本机能力自动降级")
    parser.add_argument("--voice", help="edge 音色（默认 zh-CN-XiaoxiaoNeural）或 local 引擎的系统语音名 / espeak 语音名")
    parser.add_argument("--rate", default="-10%", help="edge 引擎语速，默认 -10%")
    parser.add_argument("--no-ocr", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--max-segments", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true", help="setup-audio 只打印将要执行的命令，不实际安装")
    args = parser.parse_intermixed_args()
    if args.markdown == "self-test":
        self_test()
        return
    if args.markdown == "doctor":
        doctor()
        return
    if args.markdown == "setup-audio":
        setup_audio(args.audio_mode, dry_run=args.dry_run)
        return
    if not args.markdown:
        die("请给出原文 markdown 文件路径，或用 doctor / self-test / setup-audio 查看与准备环境")
    cmd_build(
        Path(args.markdown),
        force=args.force,
        use_ocr=not args.no_ocr,
        max_segments=args.max_segments,
        out_dir=args.out_dir,
        basename=args.basename,
        tts=args.tts,
        voice=args.voice,
        rate=args.rate,
    )


if __name__ == "__main__":
    main()
