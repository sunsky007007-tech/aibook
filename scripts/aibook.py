#!/usr/bin/env python3
"""Local illustrated-reader and audiobook builder. No model calls."""

import argparse
import base64
import hashlib
import html
import json
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
SR = 48000
GAPS = {"h1": 0.55, "h2": 0.48, "h3": 0.42, "p": 0.36, "li": 0.28, "fig": 0.32, "table": 0.30, "code": 0.30}
IMG_RE = re.compile(r"!\[([^\]]*)\]\((<[^>]+>|[^)\s]+)\)")
FIG_RE = re.compile(r"【图】路径：\s*`?([^`\n]+?\.(?:png|jpe?g|gif|webp))`?", re.I)
FENCE_RE = re.compile(r"^```")
HEAD_RE = re.compile(r"^(#{1,6})\s+(.*)$")
LIST_RE = re.compile(r"\s*(?:[-*+]|\d+[.)])\s+")
SEP_RE = re.compile(r"^\|?\s*:?-{3,}")


def die(message):
    print(message, file=sys.stderr)
    raise SystemExit(1)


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


def cmd_reader(src, dest, use_ocr, force):
    src, dest = src.resolve(), dest.resolve()
    if dest.exists() and not force:
        die(f"已存在，未覆盖：{dest}\n确认要重写就加上 --force")
    raw = unescape_md(src.read_text(encoding="utf-8"))
    found, recognized, missing = [], 0, []

    def replace_image(match):
        nonlocal recognized
        path = url_path(match.group(2))
        found.append(path)
        file_path = (src.parent / path).resolve()
        lines = ocr_image(file_path) if use_ocr and file_path.is_file() else []
        if use_ocr and not file_path.is_file():
            missing.append(path)
        if lines:
            recognized += 1
            body = "\n".join(f"- {line}" for line in lines)
        elif not file_path.is_file():
            body = "（找不到这张图片文件）"
        else:
            body = "（没有识别出文字）"
        name = Path(path).name
        return f"【图】路径：`{path}`\n\n![{name}](<{path}>)\n\n图中文字：\n\n{body}\n"

    body = IMG_RE.sub(replace_image, raw).strip() + "\n"
    title = first_title(body, src.stem)
    note = (
        f"# {title}：含图读本\n\n"
        f"读图说明：原文共引用 **{len(found)}** 张图，其中 **{recognized}** 张识别出文字。"
        "图片仍用原文里的相对路径。本文件由本地脚本生成：解开导出转义，在原位置嵌入图片，"
        "并用本机文字识别抄出图上的字。正文没有改写。\n\n---\n\n"
    )
    dest.write_text(note + body, encoding="utf-8")
    return {
        "output": str(dest),
        "images": len(found),
        "recognized": recognized,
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


def cmd_audio(src, out_dir, force, max_segments):
    src, out_dir = src.resolve(), out_dir.resolve()
    m4a = out_dir / "朗读.m4a"
    if m4a.exists() and not force:
        die(f"已存在，未覆盖：{m4a}\n确认要重录就加上 --force")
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
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True, exist_ok=True)
    if not keep:
        speech_path.write_text(fresh, encoding="utf-8")
    # `swift` sees the installed Siri voice. A swiftc binary does not.
    proc = subprocess.run(["swift", str(HERE / "synth.swift"), str(speech_path), str(tmp)], text=True)
    notes = []
    if proc.returncode not in (0, 3):
        die(f"语音合成失败，退出码 {proc.returncode}")
    wav_path = tmp / "all.wav"
    writer = wave.open(str(wav_path), "w")
    writer.setnchannels(1)
    writer.setsampwidth(2)
    writer.setframerate(SR)
    clock = 0.0
    for index, seg in enumerate(segments):
        clip = tmp / f"{seg['id']:04d}.wav"
        if clip.is_file():
            reader = wave.open(str(clip))
            count = reader.getnframes()
            frames = reader.readframes(count)
            reader.close()
            duration = count / SR
        else:
            notes.append(f"第 {seg['id']} 段合成失败")
            duration = 0.4
            frames = b"\x00\x00" * int(duration * SR)
        seg["start"] = round(clock, 3)
        clock += duration
        seg["end"] = round(clock, 3)
        writer.writeframes(frames)
        if index != len(segments) - 1:
            gap = GAPS.get(seg["kind"], 0.32)
            writer.writeframes(b"\x00\x00" * int(round(gap * SR)))
            clock += gap
    writer.close()
    out_dir.mkdir(parents=True, exist_ok=True)
    staged = out_dir / "朗读.m4a.new"
    subprocess.run(
        ["afconvert", "-f", "m4af", "-d", "aac", "-b", "128000", "-s", "0", "-q", "127", "-c", "1", str(wav_path), str(staged)],
        check=True,
    )
    staged.replace(m4a)
    title = first_title(text, src.stem)
    digest = hashlib.sha256(src.read_bytes()).hexdigest()
    timeline = {
        "title": title,
        "source": str(src),
        "source_sha256": digest,
        "voice": "Linfei",
        "voice_label": "林飞（macOS 系统自然语音，zh_CN，普通话女声）",
        "speech_rate": 0.45,
        "gap_seconds": GAPS,
        "audio": "朗读.m4a",
        "duration": round(clock, 3),
        "segment_count": len(segments),
        "notes": notes,
        "segments": segments,
    }
    (out_dir / "时间轴.json").write_text(json.dumps(timeline, ensure_ascii=False, indent=2), encoding="utf-8")
    shutil.rmtree(tmp, ignore_errors=True)
    return {
        "m4a": str(m4a),
        "timeline": str(out_dir / "时间轴.json"),
        "voice": "Linfei",
        "duration": timeline["duration"],
        "segments": len(segments),
        "notes": notes,
        "reused": False,
    }


IPAD_FIG_RE = re.compile(r"【图】路径：图片和附件/(.+?\.(?:png|jpe?g|gif|webp))", re.I)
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
    audio.src = URL.createObjectURL(new Blob(window.__ab.parts, { type: "audio/mp4" }));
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
        "voice": "Linfei",
        "rate": "放缓",
        "duration": timeline["duration"],
        "segments": [
            {"id": s["id"], "kind": s["kind"], "start": s["start"], "end": s["end"], "text": s["display"]}
            for s in timeline["segments"]
        ],
    }
    page = (HERE / "player.html").read_text(encoding="utf-8")
    page = page.replace("__TITLE__", html.escape(str(timeline["title"])))
    page = page.replace("__META__", "含图读本 · 林飞自然语音 · 语速放缓")
    blob = json.dumps(payload, ensure_ascii=False, separators=(", ", ": ")).replace("<", "\\u003c")
    return page.replace("__DATA__", blob)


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
    text = text.replace("含图读本 · 林飞自然语音 · 语速放缓", meta, 1)
    return text


def load_media(audio_path, image_dir, names, compress):
    if compress:
        print("正在压缩音频和图片…", file=sys.stderr)
        tmp = Path(tempfile.mkdtemp(prefix="aibook-ipad-"))
        try:
            speech = tmp / "speech.m4a"
            run_checked(["afconvert", "-f", "m4af", "-d", "aac", "-b", "64000", "-q", "127", "-s", "0", "-c", "1", str(audio_path), str(speech)])
            images = []
            for index, name in enumerate(names):
                target = tmp / f"{index:03d}.jpg"
                run_checked(["sips", "-s", "format", "jpeg", "-s", "formatOptions", "62", "-Z", "1200", str(image_dir / name), "--out", str(target)])
                images.append((name, target.read_bytes(), "image/jpeg"))
            return speech.read_bytes(), images
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    images = [(name, (image_dir / name).read_bytes(), image_mime(name)) for name in names]
    return audio_path.read_bytes(), images


def write_single_html(page_text, audio_bytes, images, dest):
    head, tail = page_text.rsplit("</body>", 1)
    chunk_chars = 96 * 1024
    audio_chunks = ((len(audio_bytes) + 2) // 3 * 4 + chunk_chars - 1) // chunk_chars
    building = dest.with_name(dest.name + ".building")
    dest.parent.mkdir(parents=True, exist_ok=True)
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
            handle.write(IPAD_FINISH)
            handle.write("</body>")
            handle.write(tail)
        building.replace(dest)
    finally:
        if building.exists():
            building.unlink()


def pack_html(timeline, audio_path, image_dir, dest, profile, cache=None):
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
        profile_info["meta"],
        extra_css=profile_info.get("css") or "",
        phone=profile_info.get("phone", False),
    )
    cache_key = "compressed" if profile_info["compress"] else "original"
    if cache is not None and cache_key in cache:
        audio_bytes, images = cache[cache_key]
    else:
        audio_bytes, images = load_media(audio_path, image_dir, names, profile_info["compress"])
        if cache is not None:
            cache[cache_key] = (audio_bytes, images)
    write_single_html(page, audio_bytes, images, dest)
    return {"output": str(dest), "bytes": dest.stat().st_size, "images": len(names), "open": profile_info["open"]}


def cmd_build(src, force, use_ocr, max_segments):
    src = src.resolve()
    if not src.is_file():
        die(f"找不到原文：{src}")
    book = src.parent
    reader_path = src.with_name(src.stem + "-含图读本.md")
    computer_path = book / f"{src.stem}mac朗读.html"
    ipad_path = book / f"{src.stem}ipad朗读.html"
    iphone_path = book / f"{src.stem}iphone朗读.html"
    out_dir = book / "朗读"
    m4a = out_dir / "朗读.m4a"
    timeline_path = out_dir / "时间轴.json"
    products = [reader_path, computer_path, ipad_path, iphone_path]
    if all(path.exists() for path in products) and not force:
        die("已存在，未覆盖：\n" + "\n".join(str(path) for path in products) + "\n确认要重做就加上 --force")
    if force or not reader_path.exists():
        reader = cmd_reader(src, reader_path, use_ocr=use_ocr, force=True)
    else:
        reader = {"output": str(reader_path), "images": len(IPAD_FIG_RE.findall(reader_path.read_text(encoding="utf-8"))), "recognized": None, "missing": [], "reused": True}
    if force or not m4a.exists() or not timeline_path.exists():
        audio = cmd_audio(reader_path, out_dir, force=True, max_segments=max_segments)
    else:
        timeline = json.loads(timeline_path.read_text(encoding="utf-8"))
        audio = {
            "m4a": str(m4a),
            "timeline": str(timeline_path),
            "voice": timeline.get("voice", "Linfei"),
            "duration": timeline.get("duration"),
            "segments": timeline.get("segment_count", len(timeline.get("segments") or [])),
            "notes": timeline.get("notes") or [],
            "reused": True,
        }
    timeline = json.loads(timeline_path.read_text(encoding="utf-8"))
    image_dir = book / "图片和附件"
    cache = {}
    computer = {"output": str(computer_path), "reused": True} if computer_path.exists() and not force else pack_html(timeline, m4a, image_dir, computer_path, "computer", cache)
    ipad = {"output": str(ipad_path), "reused": True} if ipad_path.exists() and not force else pack_html(timeline, m4a, image_dir, ipad_path, "ipad", cache)
    iphone = {"output": str(iphone_path), "reused": True} if iphone_path.exists() and not force else pack_html(timeline, m4a, image_dir, iphone_path, "iphone", cache)
    result = {
        "kind": "build",
        "source": str(src),
        "reader": reader,
        "audio": audio,
        "computer_html": computer,
        "ipad_html": ipad,
        "iphone_html": iphone,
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
    print(json.dumps({"ok": True, "samples": samples}, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description="从原文一次生成含图读本、电脑朗读和 iPad 朗读")
    parser.add_argument("markdown", nargs="?")
    parser.add_argument("--no-ocr", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--max-segments", type=int, default=0)
    args = parser.parse_intermixed_args()
    if args.markdown == "self-test":
        self_test()
        return
    if not args.markdown:
        die("请给出原文 markdown 文件路径")
    cmd_build(Path(args.markdown), force=args.force, use_ocr=not args.no_ocr, max_segments=args.max_segments)


if __name__ == "__main__":
    main()
