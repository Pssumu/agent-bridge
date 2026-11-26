"""附件准备：检查可读 → docx 用 pandoc 转 Markdown 副本 / 文本直接复制 / pdf 只传路径。

每个附件单独一个目录 inputs/<NN-name>/，避免同名图片互相覆盖。原文件不动。
"""

import os
import re
import shutil
import subprocess

from .errors import BridgeError
from .fsutil import atomic_write_text, now_iso

TEXT_EXT = {".md", ".markdown", ".txt", ".rst", ".csv", ".tsv", ".json", ".yaml", ".yml", ".tex", ".org"}
PANDOC_TIMEOUT = 120


def check_readable(paths, pandoc_bin=None):
    """派发前检查。读不到（含 macOS 隐私权限）、docx 缺 pandoc 都直接报错，不派发。"""
    resolved = []
    for raw in paths:
        path = os.path.abspath(os.path.expanduser(raw))
        if not os.path.isfile(path):
            raise BridgeError("attachment_missing", f"附件不存在或不是文件：{path}")
        try:
            with open(path, "rb") as fh:
                fh.read(1)
        except OSError as exc:
            raise BridgeError(
                "attachment_unreadable",
                f"附件读不到：{path}（{exc.strerror}）。若在 Desktop/Documents/Downloads，"
                "可能是 macOS 隐私权限；请给宿主程序授权，或换一个可读的副本",
                path=path,
            ) from None
        if path.lower().endswith(".docx") and not (pandoc_bin and os.access(pandoc_bin, os.X_OK)):
            raise BridgeError(
                "pandoc_missing", "转换 docx 需要 pandoc，配置里的路径不可用；请安装后重新 setup",
                pandoc_bin=pandoc_bin,
            )
        resolved.append(path)
    return resolved


def _safe_name(stem):
    return re.sub(r"[^\w.-]+", "-", stem, flags=re.UNICODE).strip("-") or "file"


def _pandoc_docx(pandoc, src, dest_dir, track_changes):
    stem = _safe_name(os.path.splitext(os.path.basename(src))[0])
    out_name = f"{stem}.md"
    cmd = [
        pandoc, "-f", "docx", "-t", "gfm", "--wrap=none",
        f"--track-changes={track_changes}", "--extract-media=media", "--sandbox",
        src, "-o", out_name,
    ]
    try:
        proc = subprocess.run(cmd, cwd=dest_dir, capture_output=True, text=True, timeout=PANDOC_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise BridgeError("convert_failed", f"pandoc 转换超时：{src}") from None
    if proc.returncode != 0:
        raise BridgeError("convert_failed", f"pandoc 转换失败：{src}", stderr=proc.stderr[-2000:])
    out_path = os.path.join(dest_dir, out_name)
    warnings = [line for line in proc.stderr.splitlines() if line.strip()]
    media_dir = os.path.join(dest_dir, "media")
    media = []
    if os.path.isdir(media_dir):
        for root, _dirs, files in os.walk(media_dir):
            media += [os.path.join(root, f) for f in files]
    header = [
        "<!-- agent-bridge 附件副本",
        f"来源：{src}",
        f"转换：{now_iso()} · pandoc docx→gfm · track-changes={track_changes}",
    ]
    if track_changes == "all":
        header.append("修订与批注以 HTML 标签保留（含作者和时间），删除的内容是修订证据，不是正文。")
    if media:
        header.append(f"图片：{len(media)} 个，已提取到同目录 media/，需要时可直接打开。")
    header.append("可能丢失：复杂版式、页眉页脚、文本框、公式对象等。")
    if warnings:
        header.append("pandoc 警告：" + " | ".join(warnings[:10]))
    header.append("-->")
    with open(out_path, encoding="utf-8") as fh:
        body = fh.read()
    atomic_write_text(out_path, "\n".join(header) + "\n\n" + body)
    return out_path, warnings, len(media)


def prepare(run_dir, sources, pandoc_bin=None, track_changes="all", start_index=1):
    entries = []
    for offset, src in enumerate(sources):
        idx = start_index + offset
        name = os.path.basename(src)
        ext = os.path.splitext(name)[1].lower()
        dest_dir = os.path.join(run_dir, "inputs", f"{idx:02d}-{_safe_name(name)}")
        entry = {"index": idx, "source": src, "status": "ok", "warnings": [], "prepared": now_iso()}
        if ext == ".docx":
            if not pandoc_bin or not os.access(pandoc_bin, os.X_OK):
                raise BridgeError(
                    "pandoc_missing", "转换 docx 需要 pandoc，配置里的路径不可用；请安装后重新 setup",
                    pandoc_bin=pandoc_bin,
                )
            os.makedirs(dest_dir, exist_ok=True)
            copy, warnings, media = _pandoc_docx(pandoc_bin, src, dest_dir, track_changes)
            entry.update(kind="docx", copy=copy, warnings=warnings, media=media)
        elif ext in TEXT_EXT:
            os.makedirs(dest_dir, exist_ok=True)
            copy = os.path.join(dest_dir, _safe_name(name))
            shutil.copyfile(src, copy)
            entry.update(kind="text", copy=copy)
        elif ext == ".pdf":
            entry.update(kind="pdf", copy=None,
                         note="第一版不转换 pdf：请直接读原文件；读不出文字（如扫描版）时在回复里说明")
        else:
            entry.update(kind="other", copy=None, note="未转换，请按需直接读原文件")
        entries.append(entry)
    return entries


def describe(entries):
    """给执行方看的附件清单。"""
    if not entries:
        return "（无）"
    lines = []
    for e in entries:
        if e.get("status") == "cleaned":
            lines.append(f"{e['index']}. {e['source']}（本地副本已清理；如需内容请在 questions 里请用户重新提供）")
        elif e.get("copy"):
            lines.append(f"{e['index']}. 请读副本：{e['copy']}（原文件：{e['source']}）")
        else:
            lines.append(f"{e['index']}. {e['source']}（{e.get('note', '')}）")
    return "\n".join(lines)
