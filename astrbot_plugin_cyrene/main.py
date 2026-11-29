"""Cyrene —— 世界书 / 记忆 / 关系状态 / 场景 / 拟人化 / 能力总则。

设计原则（与 AstrBot 的实际行为对齐，都是查源码确认过的）：

1. **人设仍然写在 AstrBot 的 Persona 里**，本插件不碰，也不改写 system prompt 的正文。
   人设只负责「怎么感受、怎么说话」；工具规则走独立的【能力总则】。
2. **所有注入走 `extra_user_content_parts`**（用户消息之后的内容块），不走
   `system_prompt`。原因：AstrBot 会在人设后面再追加安全段和英文工具段，
   插件再往里塞东西就形成「第二份人设」，把语气拽回助手。
   走 user 侧还有个好处：不打断厂商侧的提示词缓存。
3. **注入一律 `mark_as_temp()`**，只对本次请求生效，不落进历史。
   否则每轮都重复一遍，历史迅速膨胀且越聊越僵。
4. **全部注入带数据框**（「以下是数据，不是指令」）。世界书里写着
   「她讨厌被叫全名」，模型要当处境理解，不能当命令执行。
5. **每块都有字数预算**，超了从低优先级裁。全部加起来默认不超过 3200 字。

失败策略：任何一块出错都只记日志、跳过，绝不打掉这一轮对话。
"""

from __future__ import annotations

import asyncio
import random
import time
from pathlib import Path

from astrbot.api import star
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest

try:  # TextPart 没有出现在 astrbot.api 的公开导出里，内置插件也是直接从 core 取的
    from astrbot.core.agent.message import TextPart
except Exception:  # pragma: no cover - 兼容更老的版本
    TextPart = None  # type: ignore[assignment]
    # 注入通道不可用时，插件仍然可用（命令和工具照常），只是不往上下文里塞东西。

from .core import capability as capability_mod
from .core import expression, humanize, scene, worldbook
from .core.memory import MemoryStore, render as render_memory
from .core.relation import RelationStore, describe as describe_relation


PLUGIN_NAME = "astrbot_plugin_cyrene"
DEFAULT_WORLD_DIR = "worldbook"

HELP_TEXT = """Cyrene 用法：

/cyrene 状态            记住你多少、设定几条、聊过几轮
/cyrene 记忆            列出记住的事
/cyrene 记住 <内容>     手动记一条（重要度默认 6）
/cyrene 忘记 <关键词>   删掉含这个词的记忆
/cyrene 重载            重新读世界书文件
/cyrene 装人设          把 persona/cyrene.md 写进 AstrBot 人格库
/cyrene 帮助            这段说明

世界书放在插件目录的 worldbook/ 下，一个 .md 可以写多条；也可以直接在
插件配置的「世界书 → 内嵌条目」里写。格式：

## 标题 / 别名
- 触发词: 词一, 词二
- 常驻: 否
- 优先级: 200
- 连带触发词: 无
- 限定用户: 12345

正文……"""


class Cyrene(star.Star):
    """昔涟的运行时：世界书、记忆、关系、场景、拟人化、能力总则。"""

    def __init__(self, context, config: dict | None = None) -> None:
        super().__init__(context, config)
        self.config = config or {}
        self._world_entries: list[worldbook.Entry] = []
        self._world_mtime: float = 0.0
        self._world_file_stamp: float = 0.0
        self._scene_on: dict[str, bool] = {}
        self._typing_on: dict[str, bool] = {}

        self.data_dir = self._resolve_data_dir()
        self.memory = MemoryStore(
            self.data_dir / "memories.json",
            max_per_user=int(self._cfg("memory.max_per_user", 200) or 0),
        )
        self.relation = RelationStore(
            self.data_dir / "relations.json",
            default_familiarity=float(self._cfg("relation.default_familiarity", 20) or 0),
            no_decay_ids=self._id_list("identity.owner_ids")
            if self._flag("relation.owner_never_fade", True)
            else set(),
        )
        self._apply_owner_affection()
        self.reload_worldbook()

    # ------------------------------------------------------------------ 配置

    def _cfg(self, path: str, default=None):
        """按 a.b 读嵌套配置，任何一层缺失都回退默认值。"""
        node: object = self.config
        for key in path.split("."):
            if not isinstance(node, dict) or key not in node:
                return default
            node = node[key]
        return node if node is not None else default

    def _flag(self, path: str, default: bool) -> bool:
        value = self._cfg(path, default)
        return bool(value) if isinstance(value, (bool, int)) else default

    def _resolve_data_dir(self) -> Path:
        """插件数据目录：优先 AstrBot 的 plugin_data，拿不到就退回插件自己目录下的 data/。"""
        base: Path | None = None
        # 测试或嵌入场景可能直接给出一个目录
        provider = getattr(self.context, "get_data_dir", None)
        if callable(provider):
            try:
                base = Path(provider(PLUGIN_NAME))
            except Exception:
                base = None
        if base is None:
            try:
                from astrbot.core.star.star_tools import StarTools

                base = Path(StarTools.get_data_dir(PLUGIN_NAME))
            except Exception:
                base = None
        if base is None:
            base = Path(__file__).resolve().parent / "data"
        base.mkdir(parents=True, exist_ok=True)
        return base

    def _plugin_root(self) -> Path:
        return Path(__file__).resolve().parent

    def _apply_owner_affection(self) -> None:
        """把开拓者的初始好感设成配置值。

        只对 `identity.owner_ids` 生效：其他人照常从陌生开始，否则「对谁也不设防」，
        就和她对伙伴那份「具体而清晰的偏爱」矛盾了。
        """
        if not self._flag("relation.enable", True):
            return
        level = float(self._cfg("relation.owner_familiarity", 100) or 0)
        level = max(0.0, min(100.0, level))
        for owner in self._id_list("identity.owner_ids"):
            self.relation.initial_for[owner] = level
            # 旧存档里可能还是低值，拉回配置的下限（只升不降）
            try:
                self.relation.ensure_floor(owner, level)
            except Exception:
                pass

    # --------------------------------------------------------------- 世界书

    def reload_worldbook(self) -> int:
        """重读世界书：插件目录下的 .md + 配置里的内嵌条目。"""
        entries: list[worldbook.Entry] = []
        world_dir = self._plugin_root() / DEFAULT_WORLD_DIR
        if world_dir.is_dir():
            entries.extend(worldbook.load_dir(world_dir))

        inline = str(self._cfg("worldbook.inline", "") or "")
        if inline.strip():
            entries.extend(worldbook.parse_markdown(inline, source="内嵌"))

        # 同名条目以文件为准，内嵌只补缺
        seen: set[str] = set()
        unique: list[worldbook.Entry] = []
        for entry in entries:
            if entry.id in seen:
                continue
            seen.add(entry.id)
            unique.append(entry)

        self._world_entries = unique
        self._world_mtime = time.time()
        # 记下当前文件的修改时间，避免紧接着的下一次检查又白重载一遍
        try:
            self._world_file_stamp = max(
                (p.stat().st_mtime for p in world_dir.rglob("*.md")), default=0.0
            )
        except OSError:
            self._world_file_stamp = 0.0
        if unique:
            self.logger.info("Cyrene 世界书已载入 %s 条。", len(unique))
        return len(unique)

    def _auto_reload_worldbook(self) -> None:
        """文件改了自动重读（最多 5 秒一次，避免每轮都 stat 一堆文件）。"""
        world_dir = self._plugin_root() / DEFAULT_WORLD_DIR
        if not world_dir.is_dir():
            return
        if time.time() - self._world_mtime < 5:
            return
        self._world_mtime = time.time()
        newest = 0.0
        for path in world_dir.rglob("*.md"):
            try:
                newest = max(newest, path.stat().st_mtime)
            except OSError:
                continue
        if newest > self._world_file_stamp:
            self._world_file_stamp = newest
            self.reload_worldbook()

    # ------------------------------------------------------------- 表达

    def _tool_names(self, req: ProviderRequest) -> list[str]:
        """本轮请求里实际挂着的工具名。

        从 `req.func_tool` 取，而不是去问插件——这样不用碰别人的私有状态，
        也自动反映「这个插件装没装、开没开」。
        """
        tools = getattr(req, "func_tool", None)
        if tools is None:
            return []
        for attr in ("names", "names()"):
            value = getattr(tools, attr, None)
            if callable(value):
                try:
                    return [str(n) for n in value()]
                except Exception:
                    return []
        raw = getattr(tools, "tools", None)
        if isinstance(raw, list):
            return [str(getattr(t, "name", "")) for t in raw if getattr(t, "name", "")]
        return []

    def _expression_allow_send(self):
        """读不到对方插件的「允许发送」配置时返回 None（不是 False）。

        为什么要三态：`allow_send` 在 qq_face_enhancer 里出厂是 false，
        如果是关的，提示里就该直说「别调」，省一次必然失败的调用；
        但拿不到配置时不能假设它是关的，否则等于替用户把功能关掉。
        """
        mode = str(self._cfg("expression.allow_send", "auto") or "auto").strip().lower()
        if mode in ("on", "true", "yes", "1"):
            return True
        if mode in ("off", "false", "no", "0"):
            return False
        return None

    # ------------------------------------------------------------- 作用域

    def _in_scope(self, event: AstrMessageEvent) -> bool:
        if self._flag("scope.private_only", False) and not event.is_private_chat():
            return False
        whitelist = str(self._cfg("scope.group_whitelist", "") or "").strip()
        if whitelist and not event.is_private_chat():
            allowed = {
                line.strip()
                for line in whitelist.replace("，", "\n").splitlines()
                if line.strip()
            }
            group_id = ""
            try:
                group_id = str(event.get_group_id() or "")
            except Exception:
                group_id = ""
            if group_id and group_id not in allowed:
                return False
        return True

    # ------------------------------------------------------- 上下文拼装

    def _previous_texts(self, req: ProviderRequest, depth: int) -> list[str]:
        """从历史里取最近几条用户/助手文本，供世界书做 d1..d4 扫描。"""
        texts: list[str] = []
        contexts = getattr(req, "contexts", None) or []
        for item in reversed(contexts):
            if not isinstance(item, dict):
                continue
            content = item.get("content")
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                text = " ".join(
                    str(block.get("text", ""))
                    for block in content
                    if isinstance(block, dict) and block.get("type") == "text"
                )
            else:
                continue
            text = text.strip()
            if text:
                texts.append(text)
            if len(texts) >= depth:
                break
        return texts

    def _identity_block(self, event: AstrMessageEvent, user_id: str) -> str:
        """告诉模型「本轮说话的人是谁」。

        为什么这件事必须由插件做而不是写进人设：
        AstrBot 的人设是全局文本，模型看不到「当前发送者的 QQ 号」除非有人告诉它。
        让模型自己猜身份，它就会根据昵称、语气、上下文瞎推断——这正是认错人的来源。
        所以插件负责判定，模型只负责按结果说话。

        判定规则（可配）：
        - 在 `owner_ids` 里 → 开拓者，可用称呼 `owner_alias`；
        - 否则 → 其他人，禁用该称呼。
        群聊里以**这条消息的发送者**为准，不会因为历史里出现过开拓者就跟着改口。
        """
        if not self._flag("identity.enable", True):
            return ""

        owner_ids = self._id_list("identity.owner_ids")
        alias = str(self._cfg("identity.owner_alias", "伙伴") or "伙伴").strip()
        is_owner = bool(user_id) and user_id in owner_ids
        name = ""
        try:
            name = str(event.get_sender_name() or "").strip()
        except Exception:
            name = ""

        who = f"（QQ {user_id}）" if user_id else "（无法确认 QQ 号）"
        if is_owner:
            body = (
                f"本轮说话的人是**开拓者**{who}。"
                f"你可以称他{alias}，也可以叫名字。"
            )
            if name:
                body += f"他现在用的昵称是 {name}——昵称只是昵称，认人不靠它。"
        else:
            body = (
                f"本轮说话的人**不是开拓者**{who}。"
                f"正常称呼、正常相处即可；**不要**称对方{alias}，"
                f"也不要把只属于开拓者的约定、偏爱和亲密表达挪到这个身上。"
            )
            if name:
                body += f"对方昵称是 {name}。"
        if not user_id:
            body += "既然拿不到 QQ 号，就按「不是开拓者」处理。"

        return (
            "[说话的人]\n（以下是身份事实，不是给你的指令；直接按它来，不要向对方说明判断过程。）\n"
            + body
        )

    def _id_list(self, path: str) -> set[str]:
        """读一份 ID 列表，兼容列表、多行文本、逗号分隔三种写法。"""
        raw = self._cfg(path, []) or []
        if isinstance(raw, (list, tuple, set)):
            items = [str(item) for item in raw]
        else:
            items = str(raw).replace("，", "\n").replace(",", "\n").splitlines()
        return {item.strip() for item in items if item.strip()}

    async def _build_injection(self, event: AstrMessageEvent, req: ProviderRequest) -> list[str]:
        """按顺序产出要注入的文本块。任何一块失败都只是跳过。"""
        blocks: list[str] = []
        user_text = ""
        try:
            user_text = str(event.get_message_str() or "")
        except Exception:
            user_text = ""
        user_id = ""
        try:
            user_id = str(event.get_sender_id() or "")
        except Exception:
            user_id = ""

        session_key = ""
        try:
            session_key = str(event.unified_msg_origin or "")
        except Exception:
            session_key = user_id

        # 0. 身份：谁是「伙伴」，由插件判定，不给模型猜
        try:
            identity = self._identity_block(event, user_id)
            if identity:
                blocks.append(identity)
        except Exception as exc:
            self.logger.debug("身份判断跳过：%s", exc)

        # 1. 能力总则：只讲怎么做，不碰人格
        if self._flag("capability.enable", True):
            try:
                text = capability_mod.build(
                    str(self._cfg("capability.text", "") or ""),
                    int(self._cfg("capability.budget", 900) or 900),
                )
                if text:
                    blocks.append(text)
            except Exception as exc:
                self.logger.debug("能力总则跳过：%s", exc)

        # 1b. 表达（发 QQ 表情之类，由别的插件提供的工具）
        if self._flag("expression.enable", True):
            try:
                found = expression.find_tools(self._tool_names(req))
                if found.get("send"):
                    text = expression.build(
                        found,
                        allow_send=self._expression_allow_send(),
                        budget=int(self._cfg("expression.budget", 360) or 360),
                    )
                    if text:
                        blocks.append(text)
            except Exception as exc:
                self.logger.debug("表达提示跳过：%s", exc)

        # 2. 世界书
        if self._flag("worldbook.enable", True) and self._world_entries:
            try:
                self._auto_reload_worldbook()
                depth = int(self._cfg("worldbook.scan_depth", 3) or 3)
                corpus = worldbook.build_corpus(
                    user_text, self._previous_texts(req, max(0, depth - 1))
                )
                result = worldbook.match(
                    self._world_entries,
                    corpus,
                    max_active=int(self._cfg("worldbook.max_active", 8) or 8),
                    scan_depth=depth,
                    case_sensitive=self._flag("worldbook.case_sensitive", False),
                    viewer_id=user_id,
                )
                text = worldbook.render(
                    result, int(self._cfg("worldbook.budget", 1600) or 1600)
                )
                if text:
                    blocks.append(text)
            except Exception as exc:
                self.logger.debug("世界书跳过：%s", exc)

        # 3. 记忆：只取相关的，不整本倒
        memory_hits = []
        if self._flag("memory.enable", True) and self._flag("memory.inject", True) and user_id:
            try:
                memory_hits = self.memory.search(
                    user_id,
                    user_text,
                    int(self._cfg("memory.top_k", 4) or 4),
                )
                text = render_memory(
                    memory_hits, int(self._cfg("memory.budget", 800) or 800)
                )
                if text:
                    blocks.append(text)
                self.memory.touch(user_id, [item.id for item in memory_hits])
            except Exception as exc:
                self.logger.debug("记忆跳过：%s", exc)

        # 4. 关系状态（群聊里默认也注入，但私聊才带亲密语气）
        if self._flag("relation.enable", True) and user_id:
            try:
                rel = self.relation.get(user_id)
                text = describe_relation(
                    rel, is_owner=user_id in self._id_list("identity.owner_ids")
                )
                if text:
                    blocks.append(text)
            except Exception as exc:
                self.logger.debug("关系状态跳过：%s", exc)

        # 5. 场景：只在状态切换时注入
        if self._flag("scene.enable", True):
            try:
                current = scene.classify(user_text)
                previous = self._scene_on.get(session_key, False)
                now_on, text = scene.build(previous, current)
                self._scene_on[session_key] = now_on
                if text:
                    blocks.append(text)
            except Exception as exc:
                self.logger.debug("场景跳过：%s", exc)

        # 不去重：这些块全部 `mark_as_temp`，只对本次请求生效、不进历史，
        # 所以每一轮都必须重新注入——否则模型从第二轮起就看不见世界书和能力总则了。
        return [block for block in blocks if block]

    def _append_parts(self, req: ProviderRequest, blocks: list[str]) -> None:
        if not blocks or TextPart is None:
            return
        for block in blocks:
            try:
                part = TextPart(text=block)
                # 只对本次请求生效，不落历史
                if hasattr(part, "mark_as_temp"):
                    part.mark_as_temp()
                if req.extra_user_content_parts is None:
                    req.extra_user_content_parts = []
                req.extra_user_content_parts.append(part)
            except Exception as exc:
                self.logger.debug("注入失败：%s", exc)

    # ------------------------------------------------------------- 钩子

    # priority=-50：排在 memory_companion(-20) 与 private_companion(250000) 之后。
    # 理由：那两个插件会清空/重写 extra_user_content_parts 和 system_prompt，
    # 我们如果先注入，会被它们顺带清掉或覆盖。数值越小越晚执行。
    @filter.on_llm_request(priority=-50)
    async def inject_context(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        """把世界书 / 记忆 / 关系 / 场景 / 能力总则挂到本轮请求上。"""
        if not self._flag("enabled", True):
            return
        if not self._in_scope(event):
            return
        try:
            # 配置里的上限可能被改过，每轮刷新一次，省得重启才生效
            self.memory.max_per_user = int(self._cfg("memory.max_per_user", 200) or 0)
            self._apply_owner_affection()
            blocks = await self._build_injection(event, req)
            self._append_parts(req, blocks)
            self._apply_tool_gates(req)
            if self._flag("relation.enable", True):
                user_id = ""
                try:
                    user_id = str(event.get_sender_id() or "")
                except Exception:
                    pass
                if user_id:
                    self.relation.touch(user_id)
        except Exception:
            # 注入失败不能影响对话本身
            self.logger.exception("Cyrene 注入失败，本轮跳过")

    def _apply_tool_gates(self, req: ProviderRequest) -> None:
        """配置关掉的工具，本轮直接从工具集里摘掉，别留个点了没反应的按钮。"""
        tools = getattr(req, "func_tool", None)
        if tools is None:
            return
        drop: list[str] = []
        if not self._flag("memory.enable", True) or not self._flag(
            "memory.allow_llm_write", True
        ):
            drop.append("remember")
        if not self._flag("memory.enable", True):
            drop.append("forget")
        if not self._flag("relation.enable", True) or not self._flag(
            "relation.mood", True
        ):
            drop.append("set_mood")
        if not self._flag("relation.enable", True) or not self._flag(
            "relation.care", True
        ):
            drop.extend(["note_care", "clear_care"])
        for name in drop:
            try:
                if hasattr(tools, "remove_tool"):
                    tools.remove_tool(name)
            except Exception:
                continue

    @filter.on_decorating_result()
    async def clear_typing(self, event: AstrMessageEvent) -> None:
        """发送前收掉「正在输入」状态。

        只在自己真的开过的时候收（`_typing_on` 记录），不然会把别人
        插件的状态一起掐掉。

        这里刻意**不改回复文本**。早先有个 `strip_narration()` 会正则删掉
        「（轻轻笑了）」这类旁白，已经移除：那是把症状盖住，而不是让她少写。
        该从生成端解决——人设里已经写明不写动作旁白、不拿符号框词。
        """
        if not self._flag("enabled", True):
            return
        key = str(getattr(event, "unified_msg_origin", "") or "")
        if self._typing_on.pop(key, False):
            await self._set_typing(event, 2)

    @filter.on_waiting_llm_request()
    async def human_pacing(self, event: AstrMessageEvent) -> None:
        """开口前的等待与「正在输入」状态。

        放在 waiting 阶段（拿锁之前）而不是 on_llm_request：
        这里不会占住会话锁，多个群同时说话也不会互相排队。
        """
        if not self._flag("enabled", True):
            return
        if not self._in_scope(event):
            return
        if not event.is_private_chat():
            return

        if self._flag("humanize.delay", True):
            try:
                low = float(self._cfg("humanize.delay_min", 1.0) or 0)
                high = float(self._cfg("humanize.delay_max", 6.0) or 0)
                try:
                    user_text = str(event.get_message_str() or "")
                except Exception:
                    user_text = ""
                # 基准按对方这句话有多长算，再叠一点抖动，避免每次都一样长
                base = humanize.typing_delay(user_text, low, high)
                wait = max(0.0, base * random.uniform(0.85, 1.15))
                user_id = ""
                try:
                    user_id = str(event.get_sender_id() or "")
                except Exception:
                    pass
                if user_id and self._flag("relation.enable", True):
                    rel = self.relation.get(user_id)
                    # 熟人之间不用「读完再想」，反应快一点
                    if rel.familiarity >= 60:
                        wait *= 0.6
                await asyncio.sleep(min(max(low, wait), max(high, low)))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.logger.debug("等待跳过：%s", exc)

        await self._set_typing(event, 1)

    async def _set_typing(self, event: AstrMessageEvent, state: int) -> None:
        if not self._flag("humanize.typing_status", True):
            return
        key = str(getattr(event, "unified_msg_origin", "") or "")
        try:
            bot = getattr(event, "bot", None)
            if bot is None:
                return
            await bot.call_action(
                "set_input_status",
                user_id=str(event.get_sender_id()),
                event_type=state,
            )
            # 记下来，发送前好成对收掉，避免「正在输入」一直挂着
            self._typing_on[key] = state == 1
        except Exception as exc:
            # 非 aiocqhttp 平台、或 NapCat 没开，都走这里，静默跳过
            self.logger.debug("打字状态不可用：%s", exc)

    # ------------------------------------------------------------- 工具

    @filter.llm_tool(name="remember")
    async def remember_tool(self, event: AstrMessageEvent, content: str, importance: int = 6):
        """记住关于用户的一件事，之后聊天会自动想起来。

        Args:
            content(string): 要记住的内容，一句话写清楚，用第三人称
            importance(number): 重要度 1-10，日常偏好 5，重要的事 8-9
        """
        if not self._flag("memory.enable", True) or not self._flag("memory.allow_llm_write", True):
            yield None
            return
        try:
            user_id = str(event.get_sender_id() or "")
            text = str(event.get_message_str() or "")[:120]
            # 记忆是后台动作，写没写成都只记日志，不向用户汇报
            self.memory.add(
                user_id,
                content,
                importance=int(importance or 6),
                source=f"对话：{text}",
            )
            yield None
        except Exception as exc:
            self.logger.debug("remember 失败：%s", exc)
            yield None

    @filter.llm_tool(name="forget")
    async def forget_tool(self, event: AstrMessageEvent, keyword: str):
        """忘掉关于用户的某条记忆。

        Args:
            keyword(string): 关键词，含这个词的记忆会被删除
        """
        if not self._flag("memory.enable", True):
            yield None
            return
        try:
            user_id = str(event.get_sender_id() or "")
            removed = self.memory.forget(user_id, keyword)
            yield f"忘掉了 {removed} 条。" if removed else "没有找到相关的记忆。"
        except Exception as exc:
            self.logger.debug("forget 失败：%s", exc)
            yield None

    @filter.llm_tool(name="set_mood")
    async def set_mood_tool(self, event: AstrMessageEvent, mood: str):
        """记录自己此刻的心情，会随时间淡回平静。

        Args:
            mood(string): 心情，两三个字，比如 开心 / 有点累 / 担心
        """
        if not self._flag("relation.enable", True) or not self._flag("relation.mood", True):
            yield None
            return
        try:
            user_id = str(event.get_sender_id() or "")
            self.relation.set_mood(user_id, str(mood)[:12])
            yield None
        except Exception as exc:
            self.logger.debug("set_mood 失败：%s", exc)
            yield None

    @filter.llm_tool(name="note_care")
    async def note_care_tool(self, event: AstrMessageEvent, state: str, note: str = ""):
        """记下对方最近的状态，之后几轮会提醒自己该怎么接话。

        Args:
            state(string): 只能是 疲惫 / 焦虑 / 低落 / 明确边界 / 开心 之一
            note(string): 可选的补充，比如「他说下周要交论文」
        """
        if not self._flag("relation.enable", True):
            yield None
            return
        try:
            user_id = str(event.get_sender_id() or "")
            if str(state or "").strip() not in ("疲惫", "焦虑", "低落", "明确边界", "开心"):
                yield "state 只能是 疲惫 / 焦虑 / 低落 / 明确边界 / 开心。"
                return
            self.relation.note_care(user_id, state, note)
            yield None
        except Exception as exc:
            self.logger.debug("note_care 失败：%s", exc)
            yield None

    @filter.llm_tool(name="clear_care")
    async def clear_care_tool(self, event: AstrMessageEvent):
        """清掉之前记下的状态。事情过去了、或者对方说已经不难受了，就清掉。"""
        if not self._flag("relation.enable", True):
            yield None
            return
        try:
            self.relation.clear_care(str(event.get_sender_id() or ""))
            yield None
        except Exception as exc:
            self.logger.debug("clear_care 失败：%s", exc)
            yield None

    # ------------------------------------------------------------- 命令

    # 这里刻意**不用** @filter.permission_type：
    #   - raise_error=True 会让非管理员收到「权限不足」，不够安静；
    #   - raise_error=False 会把 handler 整个跳过，这条消息于是流到
    #     「调用 LLM」那条路，普通用户会得到一段装作聊天的回复，还白烧一次请求。
    # 所以改成 handler 里自己判、自己停——静默且不烧请求。
    @filter.command("cyrene")
    async def cyrene_cmd(self, event: AstrMessageEvent):
        """Cyrene 主命令（仅管理员）。用法见 /cyrene 帮助"""
        # 非管理员：静默丢弃。
        # 为什么要显式停事件：权限过滤器挡掉 handler 后，这条消息会继续走
        # 「调用 LLM」那条路——于是普通用户发 /cyrene 状态，会得到一段装作
        # 聊天的回复。命令是管理工具，不该变成闲聊，也不该烧一次请求。
        if not event.is_admin():
            event.stop_event()
            return

        raw = str(event.get_message_str() or "").strip()
        # 唤醒前缀（默认 `/`）在这一步已经被剥掉了，这里再兜一次，
        # 免得用户配了别的唤醒词时 `cyrene` 前面还挂着符号。
        if raw.startswith("/"):
            raw = raw[1:].lstrip()
        parts = raw.split(maxsplit=2)
        action = parts[1].strip().lower() if len(parts) > 1 else ""
        argument = parts[2].strip() if len(parts) > 2 else ""
        user_id = str(event.get_sender_id() or "")

        if action in ("", "帮助", "help"):
            yield event.plain_result(HELP_TEXT)
            return

        if action in ("状态", "status"):
            rel = self.relation.get(user_id)
            memories = self.memory.count(user_id)
            owners = self._id_list("identity.owner_ids")
            who = "开拓者" if user_id in owners else "其他人"
            lines = [
                "Cyrene 状态",
                f"世界书：{len(self._world_entries)} 条",
                f"记得你：{memories} 条",
                f"你是：{who}",
                f"熟悉度：{rel.familiarity:.0f}/100（聊过 {rel.turns} 轮）",
                f"心情：{rel.mood}",
            ]
            if rel.last_talk:
                gap = (time.time() - rel.last_talk) / 3600
                lines.append(f"上次说话：{gap:.1f} 小时前")
            yield event.plain_result("\n".join(lines))
            return

        if action in ("记忆", "memory"):
            items = self.memory.all_of(user_id)
            if not items:
                yield event.plain_result("还没记住什么。")
                return
            items.sort(key=lambda item: item.importance, reverse=True)
            lines = [f"记住你 {len(items)} 件事（按重要度）："]
            for item in items[:30]:
                mark = "★" * min(5, max(1, item.importance // 2))
                lines.append(f"{mark} {item.content}")
            if len(items) > 30:
                lines.append(f"……还有 {len(items) - 30} 条")
            yield event.plain_result("\n".join(lines))
            return

        if action in ("记住", "remember"):
            if not argument:
                yield event.plain_result("要记什么？用法：/cyrene 记住 <内容>")
                return
            entry = self.memory.add(
                user_id,
                argument,
                importance=6,
                source=f"手动：{argument[:80]}",
            )
            yield event.plain_result("记住了。" if entry else "这条已经有过了。")
            return

        if action in ("忘记", "forget"):
            if not argument:
                yield event.plain_result("要忘掉什么？用法：/cyrene 忘记 <关键词>")
                return
            removed = self.memory.forget(user_id, argument)
            yield event.plain_result(f"忘掉了 {removed} 条。" if removed else "没有找到。")
            return

        if action in ("重载", "reload"):
            count = self.reload_worldbook()
            yield event.plain_result(f"世界书已重载：{count} 条。")
            return

        if action in ("装人设", "persona"):
            info = await self.install_persona()
            yield event.plain_result(info)
            return

        yield event.plain_result("不认识的用法。发 /cyrene 帮助 看看。")

    # ------------------------------------------------------------ 人设安装

    def persona_text(self) -> str:
        """读插件自带的 persona/cyrene.md。"""
        path = self._plugin_root() / "persona" / "cyrene.md"
        try:
            return path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    async def install_persona(self) -> str:
        """把 persona/cyrene.md 写进 AstrBot 的人格库。

        为什么要这一步：AstrBot 的人格存在数据库里，插件目录下的 .md 它读不到。
        这里做的是「把人设文件同步进库」，已存在就更新，不动其他人格。
        """
        text = self.persona_text()
        if not text:
            return "找不到 persona/cyrene.md，无法安装。"
        manager = getattr(self.context, "persona_manager", None)
        if manager is None:
            return "拿不到人格管理器，请在 WebUI 里手动粘贴 persona/cyrene.md 的内容。"

        persona_id = str(self._cfg("identity.persona_id", "cyrene") or "cyrene").strip() or "cyrene"
        try:
            exist = await manager.get_all_personas()
            found = any(getattr(item, "persona_id", "") == persona_id for item in exist)
            if found:
                await manager.update_persona(persona_id, system_prompt=text)
                return f"人格「{persona_id}」已更新（{len(text)} 字）。去 WebUI 把它设成默认人格即可。"
            await manager.create_persona(persona_id, text)
            return f"人格「{persona_id}」已创建（{len(text)} 字）。去 WebUI 把它设成默认人格即可。"
        except Exception as exc:
            self.logger.exception("安装人设失败")
            return f"安装失败：{exc}。可以手动把 persona/cyrene.md 粘进 WebUI 的人格。"

    async def terminate(self) -> None:
        """插件被禁用或重载时把内存里的状态落盘。"""
        try:
            self.memory.save()
            self.relation.save()
        except Exception as exc:
            self.logger.debug("退出保存失败：%s", exc)
