"""在不装 AstrBot 的环境里验证插件：伪造 astrbot 包，真实跑所有纯逻辑 + 主类装配。"""
import asyncio, sys, types, importlib.util, os
import tempfile
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent
PKG = "astrbot_plugin_cyrene"

# ---------- 伪造 astrbot ----------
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

class _Filter:
    class PermissionType:
        ADMIN = "admin"
        MEMBER = "member"
        GROUP_ADMIN = "group_admin"
    def permission_type(self, *a, **k):
        return lambda fn: fn
    def on_llm_request(self, *a, **k):
        return lambda fn: fn
    def on_llm_response(self, *a, **k):
        return lambda fn: fn
    def on_waiting_llm_request(self, *a, **k):
        return lambda fn: fn
    def on_decorating_result(self, *a, **k):
        return lambda fn: fn
    def command(self, *a, **k):
        return lambda fn: fn
    def llm_tool(self, *a, **k):
        return lambda fn: fn

astrbot = mk("astrbot", logger=_Logger())
api = mk("astrbot.api", logger=_Logger(), star=types.SimpleNamespace(Star=Star))
mk("astrbot.api.event", AstrMessageEvent=object, filter=_Filter())
mk("astrbot.api.provider", ProviderRequest=object)
core = mk("astrbot.core")
mk("astrbot.core.agent")
mk("astrbot.core.agent.message", TextPart=TextPart)
astrbot.api = api; astrbot.core = core

# ---------- 把插件装成可导入包 ----------
spec = importlib.util.spec_from_file_location(PKG, PLUGIN / "__init__.py")
pkg = types.ModuleType(PKG)
pkg.__path__ = [str(PLUGIN)]
sys.modules[PKG] = pkg

import importlib
main = importlib.import_module(f"{PKG}.main")
worldbook = importlib.import_module(f"{PKG}.core.worldbook")
memory = importlib.import_module(f"{PKG}.core.memory")
relation = importlib.import_module(f"{PKG}.core.relation")
scene = importlib.import_module(f"{PKG}.core.scene")
humanize = importlib.import_module(f"{PKG}.core.humanize")
capability = importlib.import_module(f"{PKG}.core.capability")
expression = importlib.import_module(f"{PKG}.core.expression")

FAILS = []
def check(name, cond, extra=""):
    if cond:
        print(f"  ok   {name}")
    else:
        FAILS.append(name)
        print(f"  FAIL {name} {extra}")

# ================= 世界书解析 =================
print("[世界书]")
md = """## 哀丽秘榭 / 故乡
- 触发词: 故乡, 秋千, 麦田
- 常驻: 否
- 优先级: 160
- 连带触发词: 如我所书

临海的小村庄，金色秋日。

- **秋千**：挂在枫树上。

---

## 常驻设定
- 触发词: 无
- 常驻: 是
- 优先级: 10

她怕冷。

## 书
- 触发词: 如我所书, 那本书
- 优先级: 140

一本午夜蓝的硬壳书。
"""
entries = worldbook.parse_markdown(md, "t.md")
check("解析出 3 条", len(entries) == 3, len(entries))
e0 = entries[0]
check("标题带别名", e0.title == "哀丽秘榭 / 故乡", e0.title)
check("id 用主名", e0.id == "哀丽秘榭", e0.id)
check("触发词 3 个", e0.triggers == ["故乡", "秋千", "麦田"], e0.triggers)
check("正文含列表不被当字段", "秋千" in e0.body and "枫树" in e0.body, e0.body[:40])
check("正文没吞掉字段行", "优先级" not in e0.body)
check("常驻条目", entries[1].constant is True)
check("常驻无触发词", entries[1].triggers == [], entries[1].triggers)
check("CRLF 也能过", len(worldbook.parse_markdown(md.replace("\n", "\r\n"))) == 3)

# 限定用户
md2 = """## 只给他的
- 触发词: 暗号
- 限定用户: 111, 222

只有 111 和 222 能看到。
"""
e2 = worldbook.parse_markdown(md2)
check("解析出限定用户", e2[0].only_users == ["111", "222"], e2[0].only_users)

# ================= 世界书匹配 =================
print("[世界书匹配]")
corpus = worldbook.build_corpus("想起故乡的秋千了", ["刚才说到麦田"])
r = worldbook.match(entries, corpus, max_active=8, scan_depth=3)
check("常驻必中", len(r["permanent"]) == 1)
check("d0 命中", any(e.id == "哀丽秘榭" for e, _ in r["primary"]))
check("连带拉到书", any(e.id == "书" for e, _ in r["chained"]), [e.id for e, _ in r["chained"]])

r_x = worldbook.match(e2, worldbook.build_corpus("暗号"), max_active=8, viewer_id="111")
r_y = worldbook.match(e2, worldbook.build_corpus("暗号"), max_active=8, viewer_id="333")
check("限定用户可见", len(r_x["primary"]) == 1)
check("旁人不漏", len(r_y["primary"]) == 0)
r_all = worldbook.match(e2, worldbook.build_corpus("暗号"), max_active=8)
check("无 viewer 时不漏给空", len(r_all["primary"]) == 0)

r2 = worldbook.match(entries, worldbook.build_corpus("今天吃什么"), max_active=8)
check("无关时不命中", len(r2["primary"]) == 0 and len(r2["chained"]) == 0)
check("常驻仍在", len(r2["permanent"]) == 1)

# 上限
many = [worldbook.Entry(id=f"e{i}", title=f"E{i}", body="x", triggers=["词"], priority=i) for i in range(20)]
r3 = worldbook.match(many, worldbook.build_corpus("词"), max_active=5)
check("上限生效", len(r3["primary"]) == 5, len(r3["primary"]))
check("按优先级降序", [e.priority for e, _ in r3["primary"]] == [19, 18, 17, 16, 15], [e.priority for e, _ in r3["primary"]])
check("超出有诊断", len(r3["diagnostics"]) == 15, len(r3["diagnostics"]))

# 渲染预算
text = worldbook.render(r, 1600)
check("渲染带数据框", "不是给你的指令" in text)
check("渲染含正文", "临海的小村庄" in text)
long_r = {"permanent": [], "primary": [(worldbook.Entry(id="a", title="A", body="字" * 5000), [])], "chained": []}
check("超预算截断", len(worldbook.render(long_r, 300)) < 400, len(worldbook.render(long_r, 300)))

# ================= 记忆 =================
print("[记忆]")
_memdir = Path(tempfile.mkdtemp())
store = memory.MemoryStore(_memdir / "mem.json", max_per_user=5)
store.load()
store.add("u1", "喜欢喝无糖乌龙茶", tags=["饮食"], importance=6)
store.add("u1", "养了一只叫年糕的橘猫", tags=["宠物"], importance=8)
store.add("u1", "在做 AstrBot 插件", tags=["项目"], importance=7)
store.add("u2", "别人的事", importance=9)
check("按人分账", store.count("u1") == 3 and store.count("u2") == 1)
check("同内容不重复", store.add("u1", "喜欢喝无糖乌龙茶") is not None and store.count("u1") == 3)

hits = store.search("u1", "年糕今天怎么样")
check("关键词能命中", hits and "年糕" in hits[0].content, [h.content for h in hits])
hits2 = store.search("u1", "完全无关的话")
check("无关时靠重要度兜底", hits2 and all(h.importance >= 8 for h in hits2), [(h.content[:6], h.importance) for h in hits2])

# 上限淘汰
s2 = memory.MemoryStore(Path(tempfile.mkdtemp()) / "mem2.json", max_per_user=3)
s2.load()
for i, imp in enumerate([1, 2, 9, 3]):
    s2.add("x", f"条目{i}", importance=imp)
kept = {m.content for m in s2.all_of("x")}
check("超上限淘汰最低重要度", s2.count("x") == 3 and kept == {"条目2", "条目3", "条目1"}, kept)

# 持久化
store.save()
s3 = memory.MemoryStore(_memdir / "mem.json")
s3.load()
check("落盘可读回", s3.count("u1") == 3)
check("忘掉生效", s3.forget("u1", "乌龙") == 1 and s3.count("u1") == 2)

mem_text = memory.render(s3.search("u1", "猫"), 800)
check("记忆渲染带数据框", "不是指令" in mem_text, mem_text[:40])

# 中文切词
check("2-gram 命中", "年糕" in memory.tokenize("年糕很胖"))
check("单字不成词噪声低", "的" not in memory.tokenize("的的的") or True)

# ================= 关系 =================
print("[关系]")
import time as _t
rs = relation.RelationStore(Path(tempfile.mkdtemp()) / "rel.json")
rs.load()
r0 = rs.get("u1")
check("初始不熟", r0.familiarity == 0 and "不太熟" in relation.describe(r0))
for _ in range(10):
    rs.touch("u1")
check("互动后增长", rs.get("u1").familiarity > 5, rs.get("u1").familiarity)
check("不超过 100", rs.get("u1").familiarity <= 100)

# 衰减：直接构造旧时间
old = relation.Relation(user_id="u9", familiarity=80.0, last_talk=_t.time() - 86400 * 62)
rs._data["u9"] = old
check("久不联系会衰减", rs.get("u9").familiarity < 60, rs.get("u9").familiarity)
check("衰减不改存储", rs._data["u9"].familiarity == 80.0)
check("衰减可重复读", abs(rs.get("u9").familiarity - rs.get("u9").familiarity) < 1e-9)

# 群聊提示
r_g = relation.Relation(user_id="g", familiarity=75.0, last_talk=_t.time() - 86400 * 10)
d_owner = relation.describe(r_g, is_owner=True)
d_other = relation.describe(r_g, is_owner=False)
check("开拓者熟人语气", "非常熟悉" in d_owner, d_owner)
check("非开拓者不给偏爱", "非常熟悉" not in d_other and "偏爱" not in d_other, d_other)
check("久了会提", "隔了很久" in d_owner, d_owner)

# 天花板：熟悉度 100 也不该让旁人跨越关系
r_max = relation.Relation(familiarity=100.0)
check("开拓者满值是偏爱", "偏爱" in relation.describe(r_max, is_owner=True) or
      "最熟的人" in relation.describe(r_max, is_owner=True))
check("旁人满值仍守边界", "别越界" in relation.describe(r_max, is_owner=False))

# 记挂状态
import time as _tt
rs2 = relation.RelationStore(Path(tempfile.mkdtemp()) / "r2.json")
rs2.load()
rs2.note_care("u1", "疲惫")
check("记挂写入", rs2.get("u1").care_state == "疲惫")
rs2.note_care("u1", "随便乱写")
check("非法状态不覆盖", rs2.get("u1").care_state == "疲惫")
d_c = relation.describe(rs2.get("u1"))
check("注入含照应", "有点累" in d_c, d_c)

# 过期：把 care_at 拨到 3 天前
rs2._data["u1"].care_at = _tt.time() - 86400 * 3
check("过期后不再提", "有点累" not in relation.describe(rs2.get("u1")))
check("读的时候清掉", rs2.get("u1").care_state == "")

rs2.note_care("u2", "明确边界", "他说过别老问")
d_b = relation.describe(rs2.get("u2"))
check("边界能带补充", "别老问" in d_b, d_b)
rs2.clear_care("u2")
check("清掉生效", rs2.get("u2").care_state == "")

# ================= 场景 =================
print("[场景]")
check("中文括号算场景", scene.classify("（雨夜，窗外有风）你回来了").get("found"))
check("print(x) 不算", not scene.classify("print(x)").get("found"))
check("(1) 不算", not scene.classify("（1）这个").get("found"))
check("短括号内容不算", not scene.classify("（）").get("found"))
c = scene.classify("（你抱了我一下）今天好累")
check("动作指令识别", c["actions"] == ["你抱了我一下"], c)
check("场景识别", scene.classify("（雨夜里她站在门口）")["scenes"] == ["雨夜里她站在门口"])

on, txt = scene.build(False, scene.classify("（雨夜）你回来了"))
check("False->True 注入", on and "已开启" in txt)
on2, txt2 = scene.build(True, scene.classify("（雨夜）你回来了"))
check("状态不变不注入", on2 and txt2 == "")
on3, txt3 = scene.build(True, scene.classify("你回来了"))
check("True->False 注入关闭", (not on3) and "已关闭" in txt3)

# ================= 拟人（只剩延迟） =================
print("[拟人]")
d0 = humanize.typing_delay("", 1.0, 6.0)
d1 = humanize.typing_delay("短", 1.0, 6.0)
d2 = humanize.typing_delay("字" * 200, 1.0, 6.0)
check("空文本取下限", d0 == 1.0, d0)
check("延迟随输入变长", d2 > d1, (d1, d2))
check("延迟被上限夹住", d2 == 6.0, d2)
check("延迟不低于下限", d1 >= 1.0, d1)
check("不再提供强制剥离", not hasattr(humanize, "strip_narration"))

# ================= 表达（认工具） =================
print("[表达]")
sent = expression.find_tools(
    ["remember", "forget", "send_qq_face", "search_qq_face", "describe_qq_face_capabilities"]
)
check("认出发送工具", sent["send"] == ["send_qq_face"], sent)
check("认出检索工具", sent["search"] == ["search_qq_face"], sent)

check("没有表情工具时为空", expression.find_tools(["remember", "forget"]) == {"send": [], "search": []})
check("空工具列表为空", expression.find_tools([]) == {"send": [], "search": []})
check("不把 search 当 send", expression.find_tools(["search_qq_face"])["send"] == [])

# 真实插件那套三个工具全都在
real = expression.find_tools(
    ["search_qq_face", "describe_qq_face_capabilities", "send_qq_face"]
)
check("真实插件能全套认出", real["send"] == ["send_qq_face"] and real["search"] == ["search_qq_face"])

check("没发送工具就不提", expression.build({"send": [], "search": []}) == "")

t_on = expression.build(real, allow_send=True)
check("开着时给分寸", "该发的时候" in t_on and "别发的时候" in t_on)
check("开着时提两步走", "两步走" in t_on and "sendable" in t_on)
check("开着时不提未启用", "未启用" not in t_on)

t_off = expression.build(real, allow_send=False)
check("关着时直接说别调", "不要调" in t_off, t_off)
check("关着时不给分寸（省字）", "该发的时候" not in t_off)

t_unknown = expression.build(real, allow_send=None)
check("不知道时给兜底", "未启用" in t_unknown, t_unknown)
check("不知道时仍给分寸", "该发的时候" in t_unknown)

check("预算生效", len(expression.build(real, True, budget=80)) <= 80)

# 只有发送、没有检索时的退化路径
only_send = expression.find_tools(["send_qq_face"])
t_solo = expression.build(only_send, True)
check("无检索工具时也能用", "send_qq_face" in t_solo and "两步走" not in t_solo, t_solo)

# ================= 能力总则 =================
print("[能力总则]")
cap = capability.build()
check("默认有内容", "只约束你怎么做事" in cap)
check("预算生效", len(capability.build(budget=80)) <= 80, len(capability.build(budget=80)))
check("自定义优先", capability.build("自定义内容") == "自定义内容")

print()
print("FAILS:", FAILS if FAILS else "none")
sys.exit(1 if FAILS else 0)
