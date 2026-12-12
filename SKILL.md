---
name: aibook
description: >-
  From one original Markdown file, builds an illustrated reader and two
  three single-file audiobook pages (Mac, iPad, and iPhone) on this Mac, with Vision OCR and
  Linfei speech, no model calls. Use when the user asks for 含图读本, 朗读,
  有声书, audiobook, or to embed figures from a markdown export. One input only:
  the original markdown file.
---

# 含图读本与朗读

不要重写脚本，也不要打开脚本，除非命令失败。直接运行这一条命令。命令本身不调用模型。

只有一个输入：原文 markdown。不要改原文，不要改正文。

```bash
python3 ~/.cursor/skills/aibook/scripts/aibook.py "原文.md"
```

这条命令依次做完：

1. 读原文，生成含图读本：解开 `\-` 这类导出转义，在原位置嵌上原图，用本机识别抄出图中文字。不改原文，不改正文。
2. 生成电脑版朗读 html：压缩后的单文件，图和音频都在里面。左边播放，右边正文。
3. 生成 iPad 版朗读 html：压缩后的单文件，图和音频都在里面。
4. 生成 iPhone 版朗读 html：压缩后的单文件。正文在上方，播放条贴在底部，按钮和字号按小屏幕排。

已有同名输出时会拒绝覆盖。用户明确要求重做时才加 `--force`。图片找不到文字时加 `--no-ocr`，仍会嵌上原图。

运行这条命令需要离开沙箱（语音合成和 `afconvert`）。

## 产物

都写在原文旁边：

- `{原名}-含图读本.md`
- `{原名}mac朗读.html`：压缩后的单文件。在 Mac 上双击。左边播放，右边正文。正文先出现，等左上角变成「准备就绪」后再播放。
- `{原名}ipad朗读.html`：只拷这一个文件到 iPad，用 Documents（Readdle）打开。不要用「文件」的预览，共享里也没有 Safari。正文先出现，等「准备就绪」后再播放。
- `{原名}iphone朗读.html`：只拷这一个文件到 iPhone，用 Documents（Readdle）打开。不要用「文件」的预览。正文在上方，播放条在底部。等「准备就绪」后再播放。

`朗读/朗读.m4a` 和 `朗读/时间轴.json` 是合成时留下的文件，播放不依赖它们。

## 回复

把命令打印的 JSON 里的路径、图片数、识别数、语音、时长、段数和失败段告诉用户。不要把脚本源码贴进对话。

图上的文字来自本机识别，阅读顺序按位置排列，不会补写「这张图在讲什么」。那种解读仍然要看图，不能当成这个命令的结果。
