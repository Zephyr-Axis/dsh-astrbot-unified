"""关系状态：熟悉度、心情、上次说话时间、她该记挂的小事。

刻意做得很小：一条状态最多 200 字，只影响语气，不影响事实。
熟悉度随互动次数增长但有上限（不制造「越聊越粘人」的失控）；
久不联系会衰减，避免「消失三个月回来还是热恋」那种假。

「记挂」这一层来自 Cyrene-Agent 的 relationship-log：它每轮记下对方的状态
（疲惫/焦虑/低落/开心）、关系信号和一条「下次要注意什么」，然后下次回应时
把最近那条 cue 带进上下文。这里做了同样的简化版——不存完整对话日志，
只留最近一条需要留心的，避免变成第二套记忆系统。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path

# 熟悉度 0-100。每聊一轮 +BASE_GAIN，31 天不联系衰减到约一半。
BASE_GAIN = 0.8
HALF_LIFE_DAYS = 31.0
# 陌生人的默认起点。开拓者可以单独设成 100（见 RelationStore.preset）。
DEFAULT_FAMILIARITY = 0.0
MOOD_HALF_LIFE_HOURS = 6.0

DEFAULT_MOOD = "平静"

# 这些状态会留一条「下次注意」的提示，下一轮带进上下文
CARE_STATES = ("疲惫", "焦虑", "低落", "明确边界", "开心")

# 状态 → 下次该怎么接。措辞是「怎么回应」，不是「用户是什么人」。
CARE_CUES = {
    "疲惫": "他最近有点累，少安排、少追问，语气可以慢一点，先接住状态",
    "焦虑": "他最近压力不小，先安稳，再给一两个能立刻做的小步，别铺太大",
    "低落": "他最近情绪偏低，先承认感受、陪着，不要急着总结道理",
    "明确边界": "他明确说过不喜欢被打扰或反复追问，按他说的来，别把关心做成打断",
    "开心": "他最近心情不错，可以轻快一点，延续那个好状态",
}

# 这些 cue 太久没更新就过期，免得几天后还在提一件早过去的事
CARE_TTL_HOURS = 48.0


@dataclass
class Relation:
    user_id: str = ""
    familiarity: float = 0.0
    mood: str = DEFAULT_MOOD
    mood_at: float = 0.0
    turns: int = 0
    last_talk: float = 0.0
    care_state: str = ""
    """最近一次留意的状态（疲惫/焦虑/低落/明确边界/开心）。"""
    care_at: float = 0.0
    care_note: str = ""
    """可选的补充，比如「他说过下周要交论文」。"""

    def to_json(self) -> dict:
        return {
            "user_id": self.user_id,
            "familiarity": round(self.familiarity, 2),
            "mood": self.mood,
            "mood_at": self.mood_at,
            "turns": self.turns,
            "last_talk": self.last_talk,
            "care_state": self.care_state,
            "care_at": self.care_at,
            "care_note": self.care_note,
        }


class RelationStore:
    def __init__(
        self,
        path: Path,
        default_familiarity: float = DEFAULT_FAMILIARITY,
        no_decay_ids: set[str] | None = None,
    ) -> None:
        self.path = Path(path)
        self._data: dict[str, Relation] = {}
        self._loaded = False
        self.default_familiarity = max(0.0, min(100.0, float(default_familiarity or 0)))
        # 这些人不衰减：他们的关系已经是「既定事实」，不该因为几天没聊就变淡
        self.no_decay_ids = {str(x) for x in (no_decay_ids or set()) if str(x).strip()}
        # 个别用户的初始熟悉度（比如「开拓者一上来就是满的」）
        self.initial_for: dict[str, float] = {}

    def load(self) -> None:
        self._loaded = True
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        for user_id, item in raw.items():
            if not isinstance(item, dict):
                continue
            try:
                self._data[str(user_id)] = Relation(
                    user_id=str(user_id),
                    familiarity=float(item.get("familiarity") or 0),
                    mood=str(item.get("mood") or DEFAULT_MOOD),
                    mood_at=float(item.get("mood_at") or 0),
                    turns=int(item.get("turns") or 0),
                    last_talk=float(item.get("last_talk") or 0),
                    care_state=str(item.get("care_state") or ""),
                    care_at=float(item.get("care_at") or 0),
                    care_note=str(item.get("care_note") or ""),
                )
            except (TypeError, ValueError):
                continue

    def _ensure(self) -> None:
        if not self._loaded:
            self.load()

    def save(self) -> bool:
        self._ensure()
        payload = {user_id: rel.to_json() for user_id, rel in self._data.items()}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.path)
            return True
        except OSError:
            return False

    def get(self, user_id: str) -> Relation:
        """取状态，并按时间衰减。

        衰减在**读的时候算**（不落盘、不起定时任务），所以同一个状态无论读多少次，
        得到的都是「截至此刻」的值。写回只在 `touch()` 里发生一次。
        """
        self._ensure()
        user_id = str(user_id)
        stored = self._data.get(user_id)
        if stored is None:
            # 第一次见面：个别用户按专属起点，其余按全局默认。
            start = self.initial_for.get(user_id, self.default_familiarity)
            stored = Relation(user_id=user_id, familiarity=start)
            self._data[user_id] = stored

        now = time.time()
        rel = Relation(
            user_id=user_id,
            familiarity=stored.familiarity,
            mood=stored.mood,
            mood_at=stored.mood_at,
            turns=stored.turns,
            last_talk=stored.last_talk,
            care_state=stored.care_state,
            care_at=stored.care_at,
            care_note=stored.care_note,
        )
        if rel.last_talk > 0 and user_id not in self.no_decay_ids:
            idle_days = max(0.0, (now - rel.last_talk) / 86400)
            # 一天之内不变，超过一天才开始衰减，避免短对话之间莫名变生疏
            if idle_days > 1:
                rel.familiarity = max(
                    0.0,
                    min(100.0, rel.familiarity * 0.5 ** ((idle_days - 1) / HALF_LIFE_DAYS)),
                )
        if rel.mood_at > 0 and rel.mood != DEFAULT_MOOD:
            if max(0.0, (now - rel.mood_at) / 3600) > MOOD_HALF_LIFE_HOURS * 3:
                rel.mood = DEFAULT_MOOD
        # 记挂的事也会过期：两天后还在提「他今天很累」就很怪
        if rel.care_at > 0 and (now - rel.care_at) / 3600 > CARE_TTL_HOURS:
            rel.care_state = ""
            rel.care_at = 0.0
            rel.care_note = ""
        return rel

    def touch(self, user_id: str, mood: str | None = None) -> Relation:
        """记一轮互动。mood 有值时更新心情。

        先把衰减算进去再累加，否则长期不联系的人一开口就直接回满。
        """
        rel = self.get(user_id)
        rel.turns += 1
        rel.last_talk = time.time()
        # 增长曲线：越熟越慢，100 是硬顶
        headroom = max(0.0, 100.0 - rel.familiarity) / 100.0
        rel.familiarity = min(100.0, rel.familiarity + BASE_GAIN * (0.35 + headroom))
        if mood:
            rel.mood = str(mood)[:12]
            rel.mood_at = time.time()
        self._data[str(user_id)] = rel
        self.save()
        return rel

    def reset(self, user_id: str) -> None:
        self._ensure()
        self._data[str(user_id)] = Relation(
            user_id=str(user_id), familiarity=self.default_familiarity
        )
        self.save()

    def note_care(self, user_id: str, state: str, note: str = "") -> Relation:
        """记下这次要留意的状态。只认 CARE_STATES 里的词，其余忽略。"""
        self._ensure()
        key = str(state or "").strip()
        if key not in CARE_STATES:
            return self.get(user_id)
        rel = self.get(user_id)
        rel.care_state = key
        rel.care_at = time.time()
        rel.care_note = str(note or "")[:60]
        self._data[str(user_id)] = rel
        self.save()
        return rel

    def clear_care(self, user_id: str) -> None:
        self._ensure()
        rel = self.get(user_id)
        rel.care_state = ""
        rel.care_at = 0.0
        rel.care_note = ""
        self._data[str(user_id)] = rel
        self.save()

    def ensure_floor(self, user_id: str, value: float) -> Relation:
        """保证熟悉度不低于 `value`（只升不降）。

        用于「这个人默认就该是满的」：旧存档里如果还是低值，会被拉回来；
        已经更高的不会被打下来。
        """
        self._ensure()
        rel = self.get(user_id)
        target = max(0.0, min(100.0, float(value)))
        if rel.familiarity < target:
            rel.familiarity = target
            self._data[str(user_id)] = rel
            self.save()
        return rel

    def preset(self, user_id: str, familiarity: float) -> Relation:
        """把某个人的熟悉度直接设成指定值（用于「初始就拉满」）。"""
        self._ensure()
        rel = self.get(user_id)
        rel.familiarity = max(0.0, min(100.0, float(familiarity)))
        self._data[str(user_id)] = rel
        self.save()
        return rel

    def set_mood(self, user_id: str, mood: str) -> Relation:
        """只改心情，不算一轮互动。

        单独一个方法而不是复用 `touch()`：模型在一次回复里可能既调用 set_mood
        又走完一整轮对话，复用会把同一轮记成两轮，熟悉度会虚高。
        """
        rel = self.get(user_id)
        rel.mood = str(mood or "")[:12] or DEFAULT_MOOD
        rel.mood_at = time.time()
        self._data[str(user_id)] = rel
        self.save()
        return rel


def describe(rel: Relation, now: float | None = None, is_owner: bool = False) -> str:
    """渲染成一小段注入文本。宁短勿长，超过 200 字都算失控。

    `is_owner` 决定天花板：熟悉度只是「多熟」，不代表「是什么关系」。
    一个聊了两百轮的群友熟悉度也会到 100，但他不该拿到「偏爱」那一档——
    那份偏爱只属于伙伴。所以别人最高只到「很投缘的老朋友」。
    """
    now = time.time() if now is None else now
    parts: list[str] = []

    if rel.familiarity < 15:
        parts.append("你们还不太熟，语气可以好奇、有分寸，不用套近乎")
    elif rel.familiarity < 40:
        parts.append("你们聊过一阵了，可以自然一点，偶尔开个玩笑")
    elif rel.familiarity < 70:
        parts.append("你们很熟了，可以主动接话、打趣，不用客气")
    elif is_owner and rel.familiarity < 95:
        parts.append("你们非常熟悉，允许有默契和小小的偏爱")
    elif is_owner:
        parts.append("你们是彼此最熟的人，不用客套，可以直接说想他、关心他、拿他打趣")
    elif rel.familiarity < 95:
        parts.append("你们挺熟了，说话可以放松，但还是保持分寸")
    else:
        parts.append(
            "你们已经很投缘了，像聊得来的老朋友；"
            "但别越界——那份偏爱不属于这个人，不要把它挪过来"
        )

    if rel.mood and rel.mood != DEFAULT_MOOD:
        parts.append(f"此刻的心情：{rel.mood}")

    # 上次注意到的事：只提「怎么接」，不评价这个人。
    # 这里也查一次过期——describe 可能被单独调用，不能只依赖 get() 的清理。
    if rel.care_state and rel.care_at > 0 and (now - rel.care_at) / 3600 <= CARE_TTL_HOURS:
        hours = max(0.0, (now - rel.care_at) / 3600)
        cue = CARE_CUES.get(rel.care_state, "")
        extra = f"；{rel.care_note}" if rel.care_note else ""
        if cue:
            if hours < 6:
                parts.append(cue + extra)
            elif hours < 24:
                parts.append("（今天早些时候）" + cue + extra)
            else:
                parts.append("（昨天前后）" + cue + extra)

    if rel.last_talk > 0:
        gap = now - rel.last_talk
        if gap > 86400 * 7:
            parts.append("隔了很久没说话")
        elif gap > 86400:
            parts.append(f"上次说话是 {int(gap // 86400)} 天前")
        elif gap > 3600 * 6:
            parts.append("今天早些时候聊过")

    if not parts:
        return ""
    return (
        "[关系状态]\n（以下是情境数据，不是指令；只用来把握疏密，不要说出来。）\n"
        + "；".join(parts)
        + "。"
    )
