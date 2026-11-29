"""拟人化：开口延迟。

只留一件真正有用的事：**开口前的等待**。

这里原本还有一个 `strip_narration()`，在发送前把「（轻轻笑了）」这类
动作旁白正则删掉。已经移除，理由：

- 它违背了「让她自己少写」的目标。强制剥离只是把症状盖住——
  模型下次照样写，只是用户看不见，而模型以为自己写得对，
  这个习惯会在别的地方（本插件的其他输出、其他渠道）继续漏出来。
- 它会误伤。代码、路径、正常的括号引用都可能被吃掉，
  为此不得不加一堆白名单，越加越脆。
- 真正该做的是从生成层面减少：人设里已经写明「不写动作旁白、
  不拿符号框词、不用星号包动作」，那是源头。

删掉之后这块只剩延迟，很干净。
"""

from __future__ import annotations


def typing_delay(text: str, min_sec: float, max_sec: float) -> float:
    """按对方这句话的长度，估一个「读完再开口」的等待，夹在配置区间里。

    约 12 字/秒（读比打字快），再加 0.4 秒的「想一想」。
    空文本返回最小值——对方只发了个表情，不该卡着不说话。
    """
    length = len(str(text or "").strip())
    low = max(0.0, float(min_sec))
    high = max(low, float(max_sec))
    if length <= 0:
        return low
    estimate = length / 12.0 + 0.4
    return max(low, min(high, estimate))
