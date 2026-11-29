"""把主类真的跑起来：伪造 AstrBot 的 Star/event/ProviderRequest，走一遍注入链路。"""
import asyncio, sys, types, importlib.util
import tempfile
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent
PKG = "astrbot_plugin_cyrene"

def mk(name, **attrs):
    m = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    sys.modules[name] = m
    return m

class _Logger:
    def __getattr__(self, item):
        return lambda *a, **k: None

class TextPart:
    def __init__(self, text=""):
        self.text = text
        self._no_save = False
    def mark_as_temp(self):
        self._no_save = True
        return self

class Star:
    def __init__(self, context, config=None):
        self.context = context
        self.config = config or {}
        self.logger = _Logger()
    async def terminate(self):
        pass

class _PermissionType:
    ADMIN = "admin"
    MEMBER = "member"
    GROUP_ADMIN = "group_admin"

class _Filter:
    PermissionType = _PermissionType
    def __getattr__(self, name):
        return lambda *a, **k: (lambda fn: fn)

mk("astrbot", logger=_Logger())
mk("astrbot.api", logger=_Logger(), star=types.SimpleNamespace(Star=Star))
mk("astrbot.api.event", AstrMessageEvent=object, filter=_Filter())
mk("astrbot.api.provider", ProviderRequest=object)
mk("astrbot.core")
mk("astrbot.core.agent")
mk("astrbot.core.agent.message", TextPart=TextPart)

pkg = types.ModuleType(PKG); pkg.__path__ = [str(PLUGIN)]
sys.modules[PKG] = pkg
main_mod = __import__(f"{PKG}.main", fromlist=["Cyrene"])
relation_mod = __import__(f"{PKG}.core.relation", fromlist=["describe"])
Cyrene = main_mod.Cyrene

FAILS = []
def check(name, cond, extra=""):
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else f"  {extra}"))
    if not cond: FAILS.append(name)

# ---------- 伪造 event / request ----------
class ToolSet:
    def __init__(self, names): self.tools = [types.SimpleNamespace(name=n) for n in names]
    def remove_tool(self, name): self.tools = [t for t in self.tools if t.name != name]
    def names(self): return [t.name for t in self.tools]

class Req:
    def __init__(self, contexts=None, tools=None, text=""):
        self.contexts = contexts or []
        self.func_tool = ToolSet(tools) if tools else None
        self.extra_user_content_parts = []
        self.system_prompt = ""
        self.prompt = text

class Bot:
    def __init__(self): self.calls = []
    async def call_action(self, action, **kw):
        self.calls.append((action, kw))

class Event:
    def __init__(self, text="", sender="u1", private=True, group=""):
        self._text = text; self._sender = sender
        self._private = private; self._group = group
        self.unified_msg_origin = f"test:{sender}"
        self.bot = Bot()
        self.extra = {}
    def get_message_str(self): return self._text
    def get_sender_id(self): return self._sender
    def is_private_chat(self): return self._private
    def is_admin(self): return self.extra.get("_admin", False)
    def stop_event(self): self.extra["_stopped"] = True
    def is_stopped(self): return self.extra.get("_stopped", False)
    def get_group_id(self): return self._group
    def get_sender_name(self): return self.extra.get("_name", "")
    def set_extra(self, k, v): self.extra[k] = v
    def get_extra(self, k, default=None): return self.extra.get(k, default)
    def plain_result(self, text): return ("plain", text)

CONFIG = {
    "enabled": True,
    "worldbook": {"enable": True, "inline": """## 测试设定
- 触发词: 年糕
- 优先级: 100

年糕是一只橘猫。""", "scan_depth": 3, "max_active": 8, "budget": 1600, "case_sensitive": False},
    "memory": {"enable": True, "inject": True, "top_k": 4, "budget": 800, "max_per_user": 200, "allow_llm_write": True},
    "relation": {"enable": True, "mood": True},
    "scene": {"enable": True},
    "capability": {"enable": True, "text": "", "budget": 900},
    "humanize": {"typing_status": True, "delay": False, "delay_min": 0.0, "delay_max": 0.0},
    "scope": {"private_only": False, "group_whitelist": ""},
    "identity": {"enable": True, "owner_ids": ["2242272951"], "owner_alias": "伙伴"},
    "expression": {"enable": True, "allow_send": "auto", "budget": 360},
}

class Ctx:
    def get_data_dir(self, name): return Path(tempfile.mkdtemp()) / "plugdata"

async def run():
    print("[装配]")
    ctx = Ctx()
    plugin = Cyrene(ctx, CONFIG)
    check("实例化成功", plugin is not None)
    check("数据目录建立", plugin.data_dir.is_dir(), plugin.data_dir)
    check("世界书载入", len(plugin._world_entries) >= 1, len(plugin._world_entries))

    print("[注入链路]")
    ev = Event("年糕今天很乖")
    req = Req(contexts=[{"role": "user", "content": "之前说过的"}], tools=["remember","forget","set_mood"], text="年糕今天很乖")
    await plugin.inject_context(ev, req)
    parts = req.extra_user_content_parts
    check("注入了内容块", len(parts) >= 1, len(parts))
    joined = "\n".join(p.text for p in parts)
    check("包含能力总则", "能力总则" in joined)
    check("包含世界书", "年糕是一只橘猫" in joined, joined[:200])
    check("包含关系状态", "关系状态" in joined)
    check("全部标记为临时", all(p._no_save for p in parts))
    check("未改 system_prompt", req.system_prompt == "", repr(req.system_prompt))

    print("[每轮都要重注入]")
    ev2 = Event("年糕今天很乖")
    req2 = Req(contexts=[], tools=["remember","forget","set_mood"], text="年糕今天很乖")
    await plugin.inject_context(ev2, req2)
    check("第二轮同样注入（temp 不落历史）",
          len(req2.extra_user_content_parts) == len(parts),
          (len(req2.extra_user_content_parts), len(parts)))

    print("[工具门控]")
    cfg2 = dict(CONFIG)
    cfg2["memory"] = dict(CONFIG["memory"], allow_llm_write=False)
    p2 = Cyrene(Ctx(), cfg2)
    req3 = Req(tools=["remember","forget","set_mood"])
    await p2.inject_context(Event("hi"), req3)
    names = req3.func_tool.names()
    check("关掉记忆写入后 remember 被摘掉", "remember" not in names, names)
    check("forget 还在", "forget" in names, names)

    cfg3 = dict(CONFIG); cfg3["relation"] = {"enable": False, "mood": False}
    p3 = Cyrene(Ctx(), cfg3)
    req4 = Req(tools=["remember","forget","set_mood"])
    await p3.inject_context(Event("hi"), req4)
    check("关掉关系后 set_mood 被摘掉", "set_mood" not in req4.func_tool.names(), req4.func_tool.names())

    print("[身份判断]")
    ev_owner = Event("我在", sender="2242272951")
    ev_owner.set_extra("_name", "时日")
    req_o = Req(tools=[])
    await plugin.inject_context(ev_owner, req_o)
    t_o = "\n".join(p.text for p in req_o.extra_user_content_parts)
    check("开拓者被识别", "是**开拓者**" in t_o, t_o[:300])
    check("带上允许的称呼", "伙伴" in t_o)
    check("提示昵称不可靠", "昵称只是昵称" in t_o, t_o[:300])

    ev_other = Event("你好", sender="999")
    ev_other.set_extra("_name", "时日")
    req_x = Req(tools=[])
    await plugin.inject_context(ev_other, req_x)
    t_x = "\n".join(p.text for p in req_x.extra_user_content_parts)
    check("非开拓者被识别", "不是开拓者" in t_x, t_x[:300])
    check("禁止套用称呼", "不要**称对方「伙伴」" in t_x or "不要" in t_x)
    check("昵称相同也不认错", "不是开拓者" in t_x)

    # 群聊里以本条发送者为准
    ev_g = Event("我是伙伴", sender="999", private=False, group="123")
    req_g = Req(tools=[])
    await plugin.inject_context(ev_g, req_g)
    t_g = "\n".join(p.text for p in req_g.extra_user_content_parts)
    check("群聊按本条发送者判定", "不是开拓者" in t_g, t_g[:200])

    # 关掉身份
    cfg_id = dict(CONFIG); cfg_id["identity"] = {"enable": False, "owner_ids": [], "owner_alias": "伙伴"}
    p_id = Cyrene(Ctx(), cfg_id)
    req_n = Req(tools=[])
    await p_id.inject_context(Event("在吗", sender="2242272951"), req_n)
    t_n = "\n".join(p.text for p in req_n.extra_user_content_parts)
    check("关掉后不注入身份", "[说话的人]" not in t_n)

    print("[好感默认拉满]")
    rel_o = plugin.relation.get("2242272951")
    check("开拓者初始熟悉度 100", rel_o.familiarity == 100, rel_o.familiarity)
    rel_x = plugin.relation.get("888888")
    check("陌生人从 20 开始", rel_x.familiarity == 20, rel_x.familiarity)
    d_o = relation_mod.describe(rel_o, is_owner=True)
    check("满好感文案（开拓者）", "最熟的人" in d_o, d_o)
    d_x = relation_mod.describe(relation_mod.Relation(familiarity=100.0), is_owner=False)
    check("别人满好感不给偏爱文案", "最熟的人" not in d_x, d_x)
    check("别人满好感明确说别越界", "别越界" in d_x, d_x)

    # 60 天不联系：开拓者不掉，别人会掉
    import time as _time
    plugin.relation._data["2242272951"].last_talk = _time.time() - 86400 * 60
    plugin.relation._data["888888"].last_talk = _time.time() - 86400 * 60
    check("开拓者不衰减", plugin.relation.get("2242272951").familiarity == 100)
    check("别人会衰减", plugin.relation.get("888888").familiarity < 20)

    # 旧存档被拉回下限
    plugin.relation._data["2242272951"].familiarity = 12
    plugin._apply_owner_affection()
    check("旧存档拉回 100", plugin.relation._data["2242272951"].familiarity == 100,
          plugin.relation._data["2242272951"].familiarity)

    print("[表达]")
    # 桩环境里工具集里没有表情工具 -> 不该注入，也不该报错
    req_e = Req(tools=["remember", "forget"])
    await plugin.inject_context(Event("在吗"), req_e)
    t_e = "\n".join(p.text for p in req_e.extra_user_content_parts)
    check("没有表情工具时不提", "[表情]" not in t_e)
    check("注入依然正常", "能力总则" in t_e)

    # 喂一套真实插件那三个工具，验证真的会拼进去
    req_e2 = Req(tools=["search_qq_face", "describe_qq_face_capabilities", "send_qq_face"])
    await plugin.inject_context(Event("在吗"), req_e2)
    t_e2 = "\n".join(p.text for p in req_e2.extra_user_content_parts)
    check("有表情工具时提示", "[表情]" in t_e2, t_e2[:200])
    check("提示里带工具名", "send_qq_face" in t_e2 and "search_qq_face" in t_e2)

    # 只认发送，不该把 describe 当发送
    req_e3 = Req(tools=["describe_qq_face_capabilities"])
    await plugin.inject_context(Event("在吗"), req_e3)
    t_e3 = "\n".join(p.text for p in req_e3.extra_user_content_parts)
    check("只有 describe 时不提示", "[表情]" not in t_e3)

    # allow_send=off：应该直接说别调
    cfg_off = dict(CONFIG)
    cfg_off["expression"] = {"enable": True, "allow_send": "off", "budget": 360}
    p_off = Cyrene(Ctx(), cfg_off)
    req_e4 = Req(tools=["send_qq_face", "search_qq_face"])
    await p_off.inject_context(Event("在吗"), req_e4)
    t_e4 = "\n".join(p.text for p in req_e4.extra_user_content_parts)
    check("allow_send=off 时直说别调", "不要调" in t_e4, t_e4[:200])

    # 关掉整个表达
    cfg_noexp = dict(CONFIG)
    cfg_noexp["expression"] = {"enable": False, "allow_send": "auto", "budget": 360}
    p_noexp = Cyrene(Ctx(), cfg_noexp)
    req_e5 = Req(tools=["send_qq_face", "search_qq_face"])
    await p_noexp.inject_context(Event("在吗"), req_e5)
    t_e5 = "\n".join(p.text for p in req_e5.extra_user_content_parts)
    check("关掉后不提示", "[表情]" not in t_e5)

    print("[世界书按人过滤]")
    ev_o2 = Event("伙伴，还记得约定吗", sender="2242272951")
    req_o2 = Req(tools=[])
    await plugin.inject_context(ev_o2, req_o2)
    t_o2 = "\n".join(p.text for p in req_o2.extra_user_content_parts)
    check("开拓者能看到伙伴条目", "开拓者" in t_o2 and "约定" in t_o2, t_o2[:200])

    ev_x2 = Event("伙伴，还记得约定吗", sender="999")
    req_x2 = Req(tools=[])
    await plugin.inject_context(ev_x2, req_x2)
    t_x2 = "\n".join(p.text for p in req_x2.extra_user_content_parts)
    check("其他人看不到专属条目", "不肯说" not in t_x2)

    print("[作用域]")
    cfg4 = dict(CONFIG); cfg4["scope"] = {"private_only": True, "group_whitelist": ""}
    p4 = Cyrene(Ctx(), cfg4)
    req5 = Req(tools=[])
    await p4.inject_context(Event("hi", private=False, group="999"), req5)
    check("private_only 时群聊不注入", len(req5.extra_user_content_parts) == 0)

    cfg5 = dict(CONFIG); cfg5["scope"] = {"private_only": False, "group_whitelist": "123\n456"}
    p5 = Cyrene(Ctx(), cfg5)
    req6 = Req(tools=[])
    await p5.inject_context(Event("hi", private=False, group="999"), req6)
    check("群不在白名单不注入", len(req6.extra_user_content_parts) == 0)
    req7 = Req(tools=[])
    await p5.inject_context(Event("hi", private=False, group="123"), req7)
    check("群在白名单会注入", len(req7.extra_user_content_parts) > 0)

    print("[场景状态机]")
    req8 = Req(tools=[])
    await plugin.inject_context(Event("（雨夜）你回来了"), req8)
    t8 = "\n".join(p.text for p in req8.extra_user_content_parts)
    check("括号触发场景开启", "场景模式 · 已开启" in t8, t8[-200:])

    req9 = Req(tools=[])
    await plugin.inject_context(Event("今天天气不错"), req9)
    t9 = "\n".join(p.text for p in req9.extra_user_content_parts)
    check("无括号触发关闭", "场景模式 · 已关闭" in t9, t9[-200:])

    print("[不改回复文本]")
    class Comp:
        def __init__(self, t): self.text = t
    class Res:
        def __init__(self, chain): self.chain = chain
    ev6 = Event("hi")
    await plugin.human_pacing(ev6)
    _res = Res([Comp("（轻轻笑了）\n你回来了呀")])
    _res.is_llm_result = lambda: True
    ev6.get_result = lambda: _res
    await plugin.clear_typing(ev6)
    check("回复文本原样保留", ev6.get_result().chain[0].text == "（轻轻笑了）\n你回来了呀",
          repr(ev6.get_result().chain[0].text))
    check("仍然收掉打字状态", any(a == "set_input_status" and kw.get("event_type") == 2
                            for a, kw in ev6.bot.calls), ev6.bot.calls)

    print("[关闭总开关]")
    cfg7 = dict(CONFIG); cfg7["enabled"] = False
    p7 = Cyrene(Ctx(), cfg7)
    req10 = Req(tools=["remember"])
    await p7.inject_context(Event("hi"), req10)
    check("关掉后不注入", len(req10.extra_user_content_parts) == 0)
    check("关掉后不动工具", req10.func_tool.names() == ["remember"])

    print("[命令]")
    ev11 = Event("/cyrene 记住 他喜欢无糖乌龙茶")
    ev11.set_extra("_admin", True)
    out = [r async for r in plugin.cyrene_cmd(ev11)]
    check("记住命令有回执", out and out[0][0] == "plain", out)
    check("真的写进去了", plugin.memory.count("u1") >= 1, plugin.memory.count("u1"))
    ev12 = Event("/cyrene 记忆")
    ev12.set_extra("_admin", True)
    out2 = [r async for r in plugin.cyrene_cmd(ev12)]
    check("记忆命令能列出", "乌龙" in out2[0][1], out2[0][1][:80])
    ev13 = Event("/cyrene 状态")
    ev13.set_extra("_admin", True)
    out3 = [r async for r in plugin.cyrene_cmd(ev13)]
    check("状态命令能跑", "Cyrene 状态" in out3[0][1], out3[0][1][:60])

    print("[非管理员静默]")
    ev_n = Event("/cyrene 状态", sender="999")
    out_n = [r async for r in plugin.cyrene_cmd(ev_n)]
    check("非管理员无回复", out_n == [], out_n)
    check("非管理员被停事件", ev_n.is_stopped())
    ev_a = Event("/cyrene 状态", sender="2242272951")
    ev_a.set_extra("_admin", True)
    out_a = [r async for r in plugin.cyrene_cmd(ev_a)]
    check("管理员能拿到回复", bool(out_a), out_a)
    check("管理员不被停", not ev_a.is_stopped())

    print("[记挂对方状态]")
    ev_c = Event("今天好累啊", sender="u1")
    r_c = [x async for x in plugin.note_care_tool(ev_c, "疲惫", "他说下周要交论文")]
    check("note_care 静默", r_c == [None], r_c)
    check("记下来了", plugin.relation.get("u1").care_state == "疲惫")
    d_c = relation_mod.describe(plugin.relation.get("u1"))
    check("注入里有照应", "有点累" in d_c, d_c)
    r_bad = [x async for x in plugin.note_care_tool(ev_c, "随便乱写")]
    check("非法状态被拒", r_bad and "只能" in r_bad[0], r_bad)
    check("非法状态没写进去", plugin.relation.get("u1").care_state == "疲惫")
    r_cl = [x async for x in plugin.clear_care_tool(ev_c)]
    check("clear_care 静默", r_cl == [None], r_cl)
    check("清掉了", plugin.relation.get("u1").care_state == "")

    print("[工具]")
    ev14 = Event("hi")
    r1 = [x async for x in plugin.remember_tool(ev14, "喜欢下雨天", 7)]
    check("remember 工具静默", r1 == [None], r1)
    r2 = [x async for x in plugin.forget_tool(ev14, "下雨天")]
    check("forget 工具回报", r2 and "忘掉" in str(r2[0]), r2)
    r3 = [x async for x in plugin.set_mood_tool(ev14, "有点累")]
    check("set_mood 静默", r3 == [None], r3)
    check("心情记上了", plugin.relation.get("u1").mood == "有点累", plugin.relation.get("u1").mood)

    print("[退出落盘]")
    await plugin.terminate()
    check("记忆文件存在", (plugin.data_dir / "memories.json").is_file())

asyncio.run(run())
print()
print("FAILS:", FAILS if FAILS else "none")
sys.exit(1 if FAILS else 0)
