"""从执行方回复文本里取 JSON（执行方不强制 schema 时用：OpenCode、dsh）。"""

import json
import re


def extract_json(text):
    """从回复文本里取出 JSON 对象。依次尝试：每个 ``` 代码块 → 整段 → 第一个 { 到最后一个 }。
    返回第一个能解析成对象的候选；都不行就原样返回最后一个候选，让桥接层记为 bad_json（不修补、不猜）。"""
    candidates = [m.group(1) for m in re.finditer(r"```(?:json)?\s*(.*?)\s*```", text, re.S)]
    candidates.append(text.strip())
    if "{" in text and "}" in text:
        candidates.append(text[text.index("{"): text.rindex("}") + 1])
    for cand in candidates:
        try:
            if isinstance(json.loads(cand), dict):
                return cand
        except ValueError:
            continue
    return candidates[-1]
