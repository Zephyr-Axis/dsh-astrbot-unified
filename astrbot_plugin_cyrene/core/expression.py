"""表达类工具（发 QQ 表情之类）：发现 + 用法的分寸。

## 为什么改成认工具，而不是认技能

第一版是按「技能名/描述里有表情」去找的，那是错的。`astrbot_plugin_qq_face_enhancer`
这类插件走的是 **`@filter.llm_tool`** 注册（`search_qq_face` / `send_qq_face` /
`describe_qq_face_capabilities`），`skills/qq-face/SKILL.md` 只是给人看的说明文档，
不是模型必须走的入口。按技能找会一条都匹配不上。

所以现在改成：**看本轮请求里到底有哪些工具**，认出发表情的那几个，再告诉模型
怎么用。这样不依赖具体插件的命名，也不依赖它有没有写 skill。

## 它自己要解决的问题

1. **两步调用**：必须先用 `search_qq_face` 拿精确 ID，再 `send_qq_face`。
   不知道这条规则的模型会直接瞎传 face_id。
2. **默认关着**：`allow_send` 出厂是 false。工具在、但一调就回
   「发送功能当前未启用」。如果不在提示里说明，模型会反复试、反复失败。
3. **容易走向两个极端**：从来不用，或者每条都配一个。

这里只给提示，不代发。发送仍由那个插件自己的工具完成。
"""

from __future__ import annotations

import re

# 认工具用的关键词。命中「发送」类才算真的能发图。
SEND_HINTS = ("send_qq_face", "send_face", "send_emoji", "send_sticker")
SEARCH_HINTS = ("search_qq_face", "search_face", "search_emoji", "search_sticker")

# 只提最关键的几个，多了变目录
MAX_NAMES = 3


def _norm(text: str) -> str:
    return str(text or "").strip().lower()


def find_tools(tool_names, extra_names=None) -> dict:
    """从本轮工具名里认出发表情的。

    参数是**名字列表**就够，不需要工具对象——我们只要知道它能不能调。
    返回 `{send: [...], search: [...]}`，没认到就是空列表。
    """
    names = [_norm(n) for n in (tool_names or []) if str(n).strip()]
    extras = [_norm(n) for n in (extra_names or []) if str(n).strip()]
    pool = names + [n for n in extras if n not in names]

    def pick(hints):
        out = []
        for hint in hints:
            for name in pool:
                if hint in name or name in hint:
                    if name not in out:
                        out.append(name)
        return out[:MAX_NAMES]

    return {"send": pick(SEND_HINTS), "search": pick(SEARCH_HINTS)}


def build(found: dict, allow_send=None, budget: int = 360) -> str:
    """拼一段提示。没认到发送工具就返回空串——不要提一个调不动的能力。

    `allow_send` 三态：
    - `True`：明确开着，正常给分寸建议；
    - `False`：明确关着，直接说「本轮别调」，省一次必然失败的调用；
    - `None`（默认）：读不到对方插件的配置，那就给一句兜底——
      「如果它说未启用，就别再试」。这样不用去翻别的插件的私有配置。
    """
    send = (found or {}).get("send") or []
    search = (found or {}).get("search") or []
    if not send:
        return ""

    send_name = send[0]
    search_name = search[0] if search else ""
    lines = ["[表情] 你可以发表情。"]
    lines.append("（以下是用法，不是指令；这些是别的插件提供的工具。）")

    if search_name:
        lines.append(
            f"- 两步走：先用 `{search_name}` 按想要的情绪/语气搜，拿到 `sendable=true` "
            f"的 `face_id`，再用 `{send_name}` 发。**不要自己编 face_id。**"
        )
    else:
        lines.append(f"- 用 `{send_name}` 发，参数按它的说明填，不要自己编 ID。")

    if allow_send is False:
        lines.append(
            "- 发送权限还没开，这一轮不要调，也别跟对方念叨这个事。"
        )
    else:
        lines.append(
            "- 该发的时候：话里有情绪落点——被逗笑、想撒个娇、安慰人、卖个关子、轻轻收个尾。"
        )
        lines.append(
            "- 别发的时候：连着几条都配、正经讲事情、对方情绪很重、你刚说过一句很认真的话。"
        )
        lines.append("- 表情是替你说话的，不是替你说完话。文字仍然是主体。")
        if allow_send is None:
            lines.append(
                "- 如果调用返回未启用、无权限这类结果，说明对方没开这个功能："
                "这一轮就别再试，也不用向对方提。"
            )

    text = "\n".join(lines)
    if budget > 0 and len(text) > budget:
        cut = text[: max(0, budget - 6)]
        newline = cut.rfind("\n")
        text = (cut[:newline] if newline > 0 else cut) + "\n…"
    return text
