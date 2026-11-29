"""场景：用户打括号时，把括号里的内容当成情境，而不是让她也写括号。

为什么只注入「切换」而不每轮注入场景：
场景描述本来就在用户消息里，模型看得见；每轮抄一遍只会让历史膨胀。
所以这是个状态机，只在普通 ↔ 场景**状态变化**时追加一条标记。

括号判定（不放过也绝不误伤代码）：
- 中文全角括号：内容 ≥ 2 字（「雨夜」「她笑」都成立）；
- 半角括号：内容 ≥ 6 字符，避开 (1)、print(x)、a(b) 这类。
"""

from __future__ import annotations

import re

FULL = ("（", "）")
HALF = ("(", ")")

# 动作痕迹，用来区分「(你抱了我一下)」是动作指令还是场景描写
_ACTION_CHARS = re.compile(
    r"我|了|把|着|过|给|地|亲|抱|牵|摸|吻|拥|笑|哭|坐|站|走|跑|看|听|说|叹|靠|贴|蹭|抚|咬|推|拉|拽|搂"
)


def is_scene_like(content: str) -> bool:
    text = str(content or "").strip()
    if not text:
        return False
    if re.search(r"[\u4e00-\u9fff]", text):
        return len(text) >= 2
    return len(text) >= 6


def looks_like_her_action(content: str) -> bool:
    """「（你亲了我一下）」是给角色的动作指令，不是场景。"""
    text = str(content or "").strip()
    if not text.startswith("你"):
        return False
    if re.search(r"[吗呢嘛？?]$", text):
        return False
    return bool(_ACTION_CHARS.search(text))


def classify(text: str) -> dict:
    """返回 {found, actions, scenes}，都是去重后的原文。"""
    source = str(text or "")
    actions: list[str] = []
    scenes: list[str] = []

    for open_ch, close_ch in (FULL, HALF):
        pattern = re.escape(open_ch) + r"([^" + re.escape(open_ch + close_ch) + r"]{1,200})" + re.escape(close_ch)
        for match in re.finditer(pattern, source):
            content = match.group(1).strip()
            if not is_scene_like(content):
                continue
            target = actions if looks_like_her_action(content) else scenes
            if content not in target:
                target.append(content)

    return {"found": bool(actions or scenes), "actions": actions, "scenes": scenes}


SCENE_ON = (
    "[场景模式 · 已开启]\n"
    "（以下是本轮的表达方式，不是指令。）\n"
    "对方这一轮在括号里给了环境。把它当成**你已经知道他处在什么情境里**，"
    "直接顺着那个情境说话。\n"
    "**不要用括号把这些描写复述回去**——那是剧本的写法。你只要说话，"
    "让语气自然带出那份情境就够了。"
    "下一轮他没有括号时，自动回到普通对话，不需要声明。"
)

SCENE_OFF = (
    "[场景模式 · 已关闭]\n"
    "（以下是本轮的表达方式，不是指令。）\n"
    "用户这一轮没有给括号场景。回到普通对话：只说话，不写动作、神态、心理活动，"
    "不用括号或星号包装动作。"
)

ACTION_HINT = (
    "[动作指令]\n对方这一轮在括号里写了希望你做的动作：{actions}。"
    "用第一人称自然地回应它——用说的话回应，不要复述成旁白，也不要忽略。"
)


def build(previous_on: bool, current: dict) -> tuple[bool, str]:
    """返回 (新状态, 要注入的文本)。状态没变就不注入。"""
    now_on = bool(current.get("found"))
    if now_on == previous_on:
        return now_on, ""
    if now_on:
        text = SCENE_ON
        if current.get("actions"):
            text += "\n" + ACTION_HINT.format(actions="；".join(current["actions"]))
        return True, text
    return False, SCENE_OFF
