"""回执输出与回复渲染。stdout 只输出短 JSON 行，完整内容留在 run 目录里。"""

import json
import sys

VERDICT_ZH = {"approve": "通过", "needs_changes": "需要修改", "blocked": "受阻"}


def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


STATUS_ZH = {"done": "已完成", "partial": "部分完成", "blocked": "受阻"}


def render_implement_md(reply, meta, rnd):
    changes = rnd.get("changes") or {}
    lines = [
        f"# {meta.get('title') or '写入任务'} · 第 {rnd['n']} 轮结果",
        "",
        f"- run：`{meta['run_id']}`",
        f"- 执行方：{meta['worker']}（{rnd.get('model') or '默认模型'} / {rnd.get('effort') or '默认强度'}）"
        f"· 会话：`{meta.get('native_session_id')}`",
        f"- 可写目录：`{meta['project_dir']}`",
        f"- 结果：**{STATUS_ZH.get(reply.get('status'), reply.get('status'))}**",
        "",
        "## 摘要",
        "",
        reply.get("summary", "").strip(),
        "",
        "## 实际改动（桥接层核对）",
        "",
    ]
    for kind, label in (("added", "新增"), ("modified", "修改"), ("deleted", "删除")):
        for path in changes.get(kind, []):
            lines.append(f"- {label}：`{path}`")
    if not any(changes.get(k) for k in ("added", "modified", "deleted")):
        lines.append("（无）")
    claimed = set(reply.get("files_changed") or [])
    actual = set(changes.get("added", []) + changes.get("modified", []) + changes.get("deleted", []))
    if claimed != actual:
        lines += ["", f"> 注意：执行方自述改动 {sorted(claimed)} 与实际不一致，以实际为准。"]
    lines += ["", "## 说明", ""] + ([f"- {x}" for x in reply.get("notes") or []] or ["（无）"])
    lines += ["", "## 待确认", ""] + ([f"- {q}" for q in reply.get("questions") or []] or ["（无）"])
    return "\n".join(lines) + "\n"


def render_reply_md(reply, meta, rnd):
    if meta.get("task") == "implement":
        return render_implement_md(reply, meta, rnd)
    issues = reply.get("issues") or []
    questions = reply.get("questions") or []
    model = rnd.get("model") or "默认模型"
    effort = rnd.get("effort") or "默认强度"
    lines = [
        f"# {meta.get('title') or '审核'} · 第 {rnd['n']} 轮回复",
        "",
        f"- run：`{meta['run_id']}`",
        f"- 执行方：{meta['worker']}（{model} / {effort}）· 会话：`{meta.get('native_session_id')}`",
        f"- 结论：**{VERDICT_ZH.get(reply.get('verdict'), reply.get('verdict'))}**",
        "",
        "## 摘要",
        "",
        reply.get("summary", "").strip(),
        "",
        f"## 问题（{len(issues)}）",
        "",
    ]
    if not issues:
        lines.append("（无）")
    for i, it in enumerate(issues, 1):
        loc = f" `{it['location']}`" if it.get("location") else ""
        lines.append(f"{i}. **[{it.get('severity')}]**{loc} {it.get('problem', '').strip()}")
        if it.get("suggestion"):
            lines.append(f"   - 建议：{it['suggestion'].strip()}")
    lines += ["", f"## 待确认（{len(questions)}）", ""]
    lines += [f"- {q}" for q in questions] or ["（无）"]
    return "\n".join(lines) + "\n"
