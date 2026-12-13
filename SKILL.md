---
name: aibook
version: "1.2.0"
display_name: 含图读本与朗读
display_name_en: Illustrated Reader and Audiobook
description: Builds an illustrated reader, an audio track, a timeline and three single-file read-aloud pages (Mac, iPad, iPhone) from one original Markdown file, with cross-platform TTS fallback covering macOS native voice, online edge-tts, fully offline local voices and an audio-free mode, plus a configurable output directory. This skill should be used when the user asks for 含图读本, 朗读, 有声书, audiobook, embedding figures from a Markdown export, or generating read-aloud HTML pages from a Markdown document. Accepts only the original Markdown file as input.
description_zh: 从一份原文 Markdown 生成含图读本、朗读音频、时间轴和 Mac、iPad、iPhone 三个单文件朗读页面，自动按本机能力在 macOS 原生林飞语音、edge-tts 在线语音、完全离线的本地语音（pyttsx3 或 espeak-ng）与无音频降级之间选择，并支持指定产物目录。适用于含图读本、朗读、有声书、audiobook、Markdown 导出嵌回原图或生成朗读 HTML 页面的场景。仅接受一个输入，即原文 Markdown 文件。
description_en: Builds an illustrated reader, an audio track, a timeline and three single-file read-aloud pages (Mac, iPad, iPhone) from one original Markdown file, with cross-platform TTS fallback covering macOS native voice, online edge-tts, fully offline local voices and an audio-free mode, plus a configurable output directory. This skill should be used when the user asks for 含图读本, 朗读, 有声书, audiobook, embedding figures from a Markdown export, or generating read-aloud HTML pages from a Markdown document. Accepts only the original Markdown file as input.
agent_created: true
---

# 含图读本与朗读

只调用一次技能入口命令，由技能完成整条流水线。命令本身不调用大模型、不消耗模型 token。唯一输入是原文 markdown，不改原文、不改正文。

## 入口

```bash
python3 ~/.workbuddy/skills/aibook/scripts/aibook.py "原文.md"
```

用户指定产物目录时（例如要求放在 `output/`），直接加 `--out-dir`，不要把产物写回原文旁边再搬动：

```bash
python3 ~/.workbuddy/skills/aibook/scripts/aibook.py "原文.md" --out-dir output/
```

`--out-dir` 相对执行命令时的工作目录解析，需要明确位置时用绝对路径。

Windows 上若没有 `python3` 命令，改用 `python`；技能路径在 Windows 上是 `%USERPROFILE%\.workbuddy\skills\aibook\scripts\aibook.py`（PowerShell 也可用 `~` 展开）。

| 选项 | 作用 |
|---|---|
| `--out-dir DIR` | 所有产物的输出目录，默认原文所在目录 |
| `--basename NAME` | 产物文件名前缀，默认取原文件名 |
| `--tts auto\|macos\|edge\|local\|none` | 语音引擎，默认 auto 按本机能力自动降级 |
| `--voice NAME` | edge 音色（默认 `zh-CN-XiaoxiaoNeural`），或 local 引擎的系统语音 ID / espeak 语音名 |
| `--rate RATE` | edge 引擎语速，默认 `-10%` |
| `--no-ocr` | 跳过图中文字识别，仍嵌入原图 |
| `--force` | 用户明确要求重做时覆盖同名产物 |
| `--max-segments N` | 只处理前 N 段，用于试跑 |

另有环境准备命令（不处理原文，只安装/检测音频依赖）：

```bash
python ~/.workbuddy/skills/aibook/scripts/aibook.py setup-audio online   # 在线音质：edge-tts → mp3
python ~/.workbuddy/skills/aibook/scripts/aibook.py setup-audio offline  # 完全离线：pyttsx3 → wav
```

Windows 上路径同上，用 `python`；加 `--dry-run` 可只查看将要执行的 pip 命令而不实际安装。

## 规则

- 始终通过上面的单一入口调用技能。不 import 技能函数、不自写驱动脚本、不复制或改写脚本来替换合成与打包逻辑（即不 fork 技能脚本）。
- 环境缺依赖时由 `--tts auto` 自动降级，或用 `--tts local` / `--tts none` 主动选择；不要自建脚本补齐缺失环节。
- 日常调用不阅读脚本源码；只有维护、修复技能本身时才读源码。
- 不改原文、不改正文、不把脚本源码贴进对话。
- 已有同名输出默认拒绝覆盖；用户明确要求重做时才加 `--force`。
- Windows 下若 `doctor` 的 `selected_engine` 为 `none`，先询问用户要「在线音质」还是「完全离线」，运行 `setup-audio` 后再用 `--tts edge` / `--tts local` 生成；除非用户明确接受无音频，否则不要直接产出 `none` 版本。

## 环境与降级

先运行 `doctor` 可查看本机能力（可选，auto 会自动探测）：

```bash
python3 ~/.workbuddy/skills/aibook/scripts/aibook.py doctor
```

| 引擎 | 适用条件 | 产出 |
|---|---|---|
| `macos` | macOS 且具备 Xcode 命令行工具、`afconvert`、系统自然语音 Linfei（林飞） | AVSpeechSynthesizer 合成 + Vision OCR，`朗读.m4a`，页面内音频为 `audio/mp4` |
| `edge` | 已 `pip install edge-tts` 且可联网 | 逐段在线合成并拼接 mp3，`朗读.mp3`，页面内音频为 `audio/mpeg`，段间不插静音 |
| `local` | 已 `pip install pyttsx3`（Windows 走 SAPI5 系统语音）或装有 `espeak-ng` / `espeak` | **完全离线**逐段本地合成，纯标准库统一采样率并拼接 wav，`朗读.wav`，页面内音频为 `audio/wav`；装有 `ffmpeg` 时自动压成 `朗读.mp3` 或 `朗读.m4a`，段间保留停顿 |
| `none` | 以上都不可用，或显式指定 | 不产音频，时间轴按 4.6 字/秒估算时长，三份朗读页仍生成且正文完整可读 |

其他自动降级：OCR 不可用时跳过图中文字识别并仍嵌入原图；无 `sips` 时嵌入原始图片不压缩；无 `afconvert` 时跳过音频二次压缩。`auto` 的降级顺序为 macos → edge → local → none，edge-tts 全部段落合成失败（如离线）也会继续降到 local；实际降级原因写在 JSON 的 `fallbacks` 里。明确指定不可用引擎时会报错并提示改用 auto 或 none。

`macos` 引擎使用系统语音与音频转码，若执行环境限制这些调用，启用脱离沙箱的执行选项；`edge`、`local`、`none` 不需要。

## Windows 音频：在线音质与完全离线两条路径

Windows 没有 macOS 原生语音，所以音频只能走 `edge` 或 `local`。`--tts auto` 的顺序仍是 edge（在线音质，mp3）→ local（完全离线，wav/mp3）→ none；但只有依赖已安装时才会选中。先运行 `doctor`，看 `windows_audio_plan` 给出的建议。

| 目标 | 准备命令 | 生成命令 | 产物 | 说明 |
|---|---|---|---|---|
| 在线音质优先 | `setup-audio online` | `--tts edge` | `朗读.mp3` | 安装 `edge-tts`，需要联网；音色默认 `zh-CN-XiaoxiaoNeural`，可用 `--voice` 换音色。全部段落合成失败时自动降级到 local。 |
| 完全离线 | `setup-audio offline` | `--tts local` | `朗读.wav`（有 ffmpeg 时转 mp3/m4a） | 安装 `pyttsx3`，使用 Windows SAPI5 本地语音；不联网、不需要模型。默认优先 Yaoyao，未安装则退回 Huihui，再退回其他中文语音；`doctor` 会列出可用语音 ID，也可用 `--voice` 指定。也可安装 `espeak-ng` 作为替代。 |
| 明确不要音频 | 无需准备 | `--tts none` | 无音频文件 | 时间轴按字数估算时长，页面仍可阅读。 |

`setup-audio` 只负责安装与检测 Python 依赖，不会改动原文，也不会自动开始生成。若用户尚未选择路线，先问：要在线音质还是完全离线；不要因为环境缺依赖就直接给无音频版本。

注意：WorkBuddy 内置的 Python 3.13 环境可能缺少 `aiohttp`，导致 `pip install edge-tts` 报 `ResolutionImpossible`。此时改用系统 Python（例如 `py -3.11 ...`）执行 `setup-audio` 和生成命令，且两步必须用同一个 Python，否则依赖不互通。例：

```bash
py -3.11 ...\scripts\aibook.py setup-audio online
py -3.11 ...\scripts\aibook.py "原文.md" --tts edge
```

## 完全离线用法

Windows 且不能联网时，用本地语音照常跑完整流水线（音频、时间轴、三份页面都由技能产出）：

```bash
python %USERPROFILE%\.workbuddy\skills\aibook\scripts\aibook.py setup-audio offline
python %USERPROFILE%\.workbuddy\skills\aibook\scripts\aibook.py "原文.md" --out-dir output/ --tts local
```

- 没有 pyttsx3 时也可安装 `espeak-ng`，技能会自动用其 CLI（默认语音 `cmn`）；`--voice` 可指定 SAPI5 语音 ID 或 espeak 语音名。Windows 本地语音默认优先顺序为 **Yaoyao → Huihui → 其他中文语音**，一般无需传 `--voice`；如需指定其他语音，把 `doctor` 输出的完整 id（含反斜杠的注册表路径）原样传给 `--voice`，避免落到英文默认语音。Yaoyao 需要系统已安装 Microsoft Yaoyao SAPI5 语音包，可用 `doctor` 的 `sapi5_voices` 确认。
- 本地引擎的编码、重采样、拼接全部用 Python 标准库完成，**不需要联网、不需要 Xcode、不需要 swift/afconvert、不需要模型**。
- wav 为无压缩 PCM，页面体积会比 mp3/m4a 大；装有本地 `ffmpeg` 时技能会自动转码，长文也可先用 `--max-segments` 试跑。
- `local` 下时长由音频帧实测（`measured`），语音字段给出实际语音名并标注「本地离线 TTS」。

## 产物

默认写在原文旁边；指定 `--out-dir` 时，全部产物写在指定目录下，图片引用自动改写为相对该目录的正确路径（不复制原图）：

- `{前缀}-含图读本.md`
- `{前缀}mac朗读.html`、`{前缀}ipad朗读.html`、`{前缀}iphone朗读.html`：单文件，图与音频都内嵌。电脑版在 Mac 上双击；iPad / iPhone 版只拷这一个文件，用 Documents（Readdle）打开，不要用「文件」的预览；正文先出现，等「准备就绪」后再播放。iPhone 版正文在上、播放条在底部。
- `朗读/时间轴.json`：含语音、音色、段起止、时长与失败段。播放不依赖它。
- `朗读/朗读.m4a`、`朗读.mp3` 或 `朗读.wav`：按引擎生成。`none` 引擎无此文件，页面会明确提示「本机未合成语音，正文可直接阅读」。

`--basename` 可整体改掉文件名前缀；产物命名与用户指令冲突时用它，不要自行拼装文件名。

## 回复

以命令打印的 JSON 中 `summary` 为唯一权威数值来源，`reply_hint` 给出回复口径：

- 用 `outputs` 报路径；用 `images`、`recognized` 报图片数与识别数，`ocr_available` 为 false 时说明本机文字识别不可用、只嵌原图未抄图中文字。
- 用 `duration_display` 报时长，格式恒为 mm:ss 加秒数；`duration_source` 为 `estimated` 时必须注明「估算，未经音频验证」，不得当作实测；`measured` 表示由音频帧实测。
- 用 `voice_label` 报实际语音（含引擎与音色），用 `engine`、`fallbacks` 说明是否发生降级。
- 用 `segment_count` 报段数，用 `failed_segments`、`notes` 报失败段。
- 不用字数、文件大小或正则自行反推这些数字；不把脚本源码贴进对话。

符号念法由脚本的归一化规则生成，未经音频验证时明确标注；不补写「这张图在讲什么」，那种解读仍要看图，不能当成命令的结果。

## 排查

仅在命令报错或需要修技能本身时使用 `doctor`、`setup-audio --dry-run` 与 `self-test`；`self-test` 覆盖文本归一化、页面结构、时长格式、mp3 帧解析、引擎选择、wav 重采样与拼接，不依赖系统语音工具：

```bash
python3 ~/.workbuddy/skills/aibook/scripts/aibook.py self-test
```
