"""菜谱收集：做菜视频 / 家人口述 / 手写菜谱 → 一份能照着做的结构化菜谱。

视频在手机上先处理好（配音转写、字幕 OCR、关键帧），服务器只拿文字和几张图。
「适量」「一点」「炖烂」这种说不清的地方由程序找出来（不靠模型自觉），管家一次追问一个，
用户回答后 update_recipe 改草稿，直到全部变成具体的克数和时间。
"""
from __future__ import annotations

import json
import re

from ..llm import chat_json

VAGUE_AMOUNT = re.compile(r"(适量|少许|少量|一点|一些|若干|看着|差不多|酌情|随意|按口味|根据口味|凭感觉|一小撮|一撮|一把|几勺|几片|几个|几根|一勺子|一碗|一盆|一块)")
VAGUE_TIME = re.compile(r"(一会儿?|片刻|稍微|差不多了?|炖烂|炖软|煮烂|炒熟|煮熟|至熟|熟了|变色|入味|收汁|上色|软了|透了|焦黄|金黄)")
HAS_NUM = re.compile(r"\d")
HAS_GRAMS = re.compile(r"\d+(\.\d+)?\s*(克|g|毫升|ml|千克|kg|斤|两)")
# 追问优先级：热量和成败影响大的先问
HEAVY = ("油", "糖", "盐", "酱油", "生抽", "老抽", "蚝油", "黄油", "猪油", "淀粉", "面粉", "米", "面")

EXTRACT = """你是菜谱整理师，要把下面的材料整理成一份新手照着就能做出来的中文菜谱。
材料来源：{source_desc}
{material}

规则：
- 只写材料里真有的菜和步骤，不要编菜。
- 用料一律给出具体数量。原材料没写数量、或只写了「适量」「少许」「一点」的：按这道菜 servings 人份的常见做法估一个，amount 写成「约 X」
  （如「约 4 只（600 克）」「约 1 汤勺（10 克）」），并把 estimated 设为 true。不要输出「适量」。
- 原材料说清楚了的（如「两勺生抽」「500 克五花肉」）amount 写清楚，并换算 grams（1 汤勺油≈10 克，1 勺生抽≈10 克，1 小勺盐≈5 克，1 个鸡蛋≈55 克）。
- 步骤按顺序、一步一个动作，写出火候（大火/中火/小火）和时间；原材料没说时间、只说「炖烂」「炒熟」的，照原话写，并把这一步 vague 设为 true。
- 每样用料估一个热量 kcal（按 grams）。
- {frame_rule}
- 忽略广告、口播、「点赞关注」这类和做菜无关的话。
- servings 是几人份（不知道就按 2）。

只输出 JSON：
{{"title": "菜名", "servings": 2, "cuisine": "菜系", "tags": ["家常", "下饭"],
 "ingredients": [{{"name": "五花肉", "amount": "500 克", "grams": 500, "kcal": 1700, "estimated": false}},
                 {{"name": "生抽", "amount": "约 2 汤勺（20 克）", "grams": 20, "kcal": 10, "estimated": true}}],
 "steps": [{{"text": "冷水下锅焯水，水开后煮 3 分钟捞出", "minutes": 5, "frame": null, "vague": false}}],
 "tips": ["一句关键诀窍"], "cover": null}}"""

UPDATE = """这是一份正在整理的菜谱（JSON）：
{doc}

用户刚补充 / 回答：
「{answer}」

按用户的话修改菜谱：把对应的用料数量（amount、grams、kcal）、步骤的时间和火候改具体；用户说的新步骤或新用料按顺序加进去；
用户说的是口语就换成清楚的写法（「一小勺」→「1 小勺（5 克）」）。用户确认过的量去掉「约」字并把 estimated 设为 false。没提到的地方原样保留。
只输出修改后的完整 JSON（结构和原来一样）。"""

HEALTHIFY = """这道菜：
{doc}

吃的人：{who}
请给出一个「还是这个味儿、但更健康」的改法：最多 4 处改动，优先减油、减糖、减盐和换更瘦的肉，不能把菜改成另一道菜，
不能用吃的人忌口 / 过敏的东西。每处说明改哪里、改成什么、为什么吃不出太大区别、每份少多少 kcal（按 servings 算到每份）。
只输出 JSON：{{"changes": [{{"from": "3 汤勺油", "to": "1 汤勺油 + 不粘锅", "why": "五花肉自己会出油", "kcal_saved": 90, "taste_risk": "低"}}],
"why_it_still_tastes_right": "一句话"}}"""


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _vague_amount(i: dict) -> bool:
    a = str(i.get("amount") or "")
    if re.fullmatch(r"(开|清|凉|热|温)?水|高汤|冰块", str(i.get("name", ""))):   # 水「没过肉」就够了
        return False
    if not a.strip():
        return True
    if HAS_GRAMS.search(a):
        return False
    if VAGUE_AMOUNT.search(a):
        return True
    return not HAS_NUM.search(a) and not re.search(r"[一二两三四五六七八九十半]\s*(个|根|只|颗|瓣|片|块|勺|汤勺|小勺|茶匙|杯|碗|把|斤|两|克|升|毫升|罐|瓶|袋|盒|条|棵|朵|段|节)", a)


COOK = re.compile(r"(炒|煮|炖|煎|蒸|焖|烧|烤|炸|收汁|焯|卤|煲|熬|焗|烙)")


def _vague_step(s: dict) -> bool:
    """只看「加热」的步骤：有火候动作、有「炖一会」「煎到金黄」这种说法、却没写几分钟。切配腌制不算。"""
    t = str(s.get("text") or "")
    if re.search(r"\d+\s*(秒|分钟|分|小时)", t) or not COOK.search(t):
        return False
    cue = VAGUE_TIME.search(t)
    return bool(cue) and not (cue.group(0) == "入味" and not re.search(r"(炖|焖|卤|烧)", t))


def normalize(doc: dict, frames: list[str] | None = None) -> dict:
    """清洗模型输出 + 用规则重新判断哪里说不清（不信模型自己标的 vague）。"""
    frames = frames or []
    ings = []
    for i in doc.get("ingredients") or []:
        if not isinstance(i, dict) or not str(i.get("name", "")).strip():
            continue
        x = {"name": str(i["name"]).strip()[:16], "amount": str(i.get("amount") or "").strip()[:24],
             "grams": round(_num(i.get("grams"))), "kcal": round(_num(i.get("kcal")))}
        x["vague"] = _vague_amount(x)
        x["estimated"] = not x["vague"] and (bool(i.get("estimated")) or bool(re.match(r"\s*(约|大约|大概|≈|~)", x["amount"])))
        ings.append(x)
    steps = []
    for s in doc.get("steps") or []:
        if isinstance(s, str):
            s = {"text": s}
        if not isinstance(s, dict) or not str(s.get("text", "")).strip():
            continue
        f = s.get("frame")
        x = {"text": str(s["text"]).strip()[:160], "minutes": round(_num(s.get("minutes")), 1) or None,
             "frame": f if f in frames else None}
        x["vague"] = _vague_step(x)
        steps.append(x)
    serv = max(1, min(12, int(_num(doc.get("servings")) or 2)))
    total = sum(i["kcal"] for i in ings)
    out = {**{k: doc.get(k) for k in ("id", "source", "author", "healthy", "resolved", "version", "origin")},
           "title": str(doc.get("title") or "未命名的菜")[:20], "servings": serv, "cuisine": str(doc.get("cuisine") or "")[:8],
           "tags": [str(t)[:6] for t in (doc.get("tags") or [])][:5], "ingredients": ings, "steps": steps,
           "tips": [str(t)[:60] for t in (doc.get("tips") or [])][:4], "kcal_total": total, "kcal_per_serving": round(total / serv),
           "minutes": round(sum(s["minutes"] or 0 for s in steps)) or None}
    cover = doc.get("cover")
    fallback = (frames[0] if doc.get("source") == "photo" else frames[-1]) if frames else None   # 图文笔记第一张通常是成品图
    out["cover"] = cover if cover in frames else next((s["frame"] for s in reversed(steps) if s["frame"]), fallback)
    out["vague"] = _questions(out)
    return out


STOP = re.compile(r"(都清楚|都知道|不用问|别问|不问了|就这样|就这些|随便|差不多就行|按你估的|你看着办)")


def _strip_about(a: str) -> str:
    return re.sub(r"^(约|大约|大概)\s*", "", a)


def _key(d: dict, q: dict) -> str:
    """追问对应的用料名 / 第几步（文字改了也认得出是同一处）。"""
    kind, _, k = q.get("where", "").partition(":")
    try:
        k = int(k)
        return ("ing:" + d["ingredients"][k]["name"]) if kind == "ing" else f"step:{k}"
    except (ValueError, IndexError, KeyError):
        return q.get("where", "")


def _questions(d: dict) -> list[dict]:
    """说不清的地方 → 追问清单，按影响大小排序。估出来的量里，只问影响热量和成败的（油糖盐酱、主料），姜蒜胡椒这种按估计算。"""
    qs = []
    main = max((i["kcal"] for i in d["ingredients"]), default=0)
    for i in d["ingredients"]:
        if i.get("estimated"):
            i["vague"] = any(h in i["name"] for h in HEAVY) or (i["kcal"] >= 150 and i["kcal"] >= main * 0.5)
    for k, i in enumerate(d["ingredients"]):
        if i["vague"]:
            heavy = any(h in i["name"] for h in HEAVY)
            qs.append({"where": f"ing:{k}", "text": f'{i["name"]} {i["amount"] or "（没说多少）"}',
                       "ask": f'{i["name"]}大概放多少？' + (f'（先按{_strip_about(i["amount"])}算的）' if i.get("estimated") else ""),
                       "score": (3 if heavy else 1) + i["kcal"] / 200})
    for k, s in enumerate(d["steps"]):
        if s["vague"]:
            qs.append({"where": f"step:{k}", "text": s["text"][:30], "ask": f'第 {k + 1} 步大概要多久、做到什么样子？', "score": 1.5})
    qs.sort(key=lambda q: -q["score"])
    keep = {q["where"] for q in qs[:4]}            # 一份菜谱最多追问 4 处，其余按估计量
    for q in qs[4:]:
        kind, _, k = q["where"].partition(":")
        (d["ingredients"] if kind == "ing" else d["steps"])[int(k)]["vague"] = False
    return [{k: v for k, v in q.items() if k != "score"} for q in qs if q["where"] in keep]


def _interview(tb) -> list:
    """只看这一次采访：从最后一个「【录家传菜谱】」开始的对话（之前聊的记饭、排菜单不算长辈讲的内容）。"""
    d = list(tb.dialogue)
    i = max((k for k, (r, t) in enumerate(d) if r == "user" and t.startswith("【录家传菜谱】")), default=0)
    return d[i:]


def _substantive(t: str) -> bool:
    """「妈妈：就这些了」「嗯」「好的」不算讲了做法。"""
    t = re.sub(r"^\S{1,6}[：:]", "", t or "")
    t = STOP.sub("", t)
    t = re.sub(r"(讲完了?|说完了?|没有了|没了|好的|好|嗯+|哦+|啊|吧|了|呢|[。，、！？!?,.\s])", "", t)
    return len(t) >= 2


def _material(tb, source: str, text: str, image_ids: list[str]) -> tuple[str, str, list, list[str]]:
    v = tb.ctx.video or {}
    if source == "video" and v:
        frames = [f.get("id") for f in v.get("frames", []) if f.get("id") in tb.ctx.images][:8]
        lines = [f'视频时长 {round(_num(v.get("duration")))} 秒。' + (f'来源：{v["source"]}。' if v.get("source") else ""),
                 *([f'【视频文案（作者写的，常有用料和克数）】\n{str(v["caption"])[:1500]}'] if v.get("caption") else []),
                 "【配音转写】\n" + (str(v.get("transcript") or "（没有配音或没听清）")[:5000]),
                 "【画面字幕 OCR】\n" + ("\n".join(str(x) for x in v.get("ocr", []))[:2500] or "（没有）"),
                 "【关键帧】按顺序：" + "、".join(f'{f.get("id")}（{f.get("t", 0):.0f}s）' for f in v.get("frames", []) if f.get("id") in frames)]
        if text:
            lines.append("【用户补充】" + text)
        return "一段做菜短视频（抖音 / 小红书等）", "\n\n".join(lines), [tb.ctx.images[f] for f in frames], frames
    if source == "photo":
        ids = [i for i in (image_ids or list(tb.ctx.images)) if i in tb.ctx.images][:6]
        note = text or (tb.history_user[-1] if tb.history_user else "")
        return "菜谱照片：手写 / 印刷的菜谱，或小红书等图文笔记的图片（成品图、步骤图、写着配方的图）", \
            "先读出图片里的文字，再结合文案整理；成品图里看不出的用料以文案为准。\n【图片】按顺序：" + "、".join(ids) + \
            (f"\n文案 / 用户补充：{note[:1500]}" if note else ""), [tb.ctx.images[i] for i in ids], ids
    # 口述：整段采访对话（管家的问题 + 长辈的回答，「一个小时左右吧」要结合问题才知道说的是什么）
    talk = []
    for role, t in _interview(tb)[-40:]:
        t = re.sub(r"〔[^〕]*〕", "", t).strip()
        if t:
            talk.append(("问：" if role == "assistant" else "答：") + t[:400])
    return "家人口述的做法（采访对话，口语、可能跳来跳去、有方言词）", \
        "采访对话：\n" + "\n".join(talk) + (f"\n\n这道菜：{text}" if text else ""), [], []


def extract(tb, source: str = "video", text: str = "", author: str = "", image_ids: list | None = None) -> dict:
    source = source if source in ("video", "photo", "voice") else "video"
    if source == "video" and not tb.ctx.video and any(t.startswith("【录家传菜谱】") for r, t in tb.dialogue if r == "user"):
        source = "voice"
    if source == "video" and not tb.ctx.video:
        return {"error": "这一轮没有收到视频（视频只在发送的那一轮可用），请用户在「+ → 视频变菜谱」里重新选一次"}
    prev = None
    if source == "voice":
        talk = _interview(tb)
        spoken = [t for r, t in talk if r == "user" and not t.startswith("【录家传菜谱】") and _substantive(t)]
        if not spoken:   # 只说了「就这些了」「嗯」：没有任何做法内容，绝不能自己编一份菜谱出来
            return {"ok": False, "note": "长辈还没讲任何用料或做法，不用整理，也不要自己编菜谱。请她从要准备哪些东西讲起；"
                                        "如果她说讲完了，就告诉她还没录到内容，可以按住话筒再讲，或者点「结束」。"}
        mine = set(re.findall(r"〔菜谱草稿 (K[0-9a-f]{5})〕", " ".join(t for r, t in talk if r == "assistant")))
        prev = next((d for d in reversed(list(tb.docs.values())) if d.get("source") == "voice" and d.get("id") in mine), None)
        if not author:
            m = re.search(r"讲的人：(\S+)", next((t for r, t in talk if t.startswith("【录家传菜谱】")), ""))
            author = m.group(1) if m else ""
    desc, material, images, frames = _material(tb, source, text, image_ids or [])
    tb.emit({"type": "note", "text": {"video": f"读了配音、字幕和 {len(frames)} 张关键帧", "photo": "读图片里的菜谱",
                                      "voice": "整理刚才说的做法"}[source]})
    frame_rule = ("每步配一张最能看出这一步该做成什么样的关键帧 / 图片，frame 填它的 id（没有合适的填 null）；cover 填成品最好看的那张的 id"
                  if frames else "frame 和 cover 都填 null")
    raw = chat_json(EXTRACT.format(source_desc=desc, material=material, frame_rule=frame_rule), images, stats=tb.stats,
                    json_mode=True, temperature=0.2, max_tokens=3000)
    from .tools import _id
    if prev:   # 采访中：同一份菜谱出新版本，记下这一轮问清楚了哪些
        doc = normalize({**raw, "id": prev["id"], "source": "voice", "author": prev.get("author") or author[:8],
                         "version": (prev.get("version") or 1) + 1, "resolved": prev.get("resolved") or []}, [])
        before = {_key(prev, q): q["text"] for q in prev.get("vague", [])}
        after = {_key(doc, q) for q in doc["vague"]}
        doc["resolved"] = (doc["resolved"] + [t for k, t in before.items() if k not in after and t not in doc["resolved"]])[-12:]
        if STOP.search(tb.dialogue[-1][1] if tb.dialogue else ""):
            doc["vague"] = []
    else:
        doc = normalize({**raw, "id": _id("K"), "source": source, "author": author[:8], "version": 1, "resolved": [],
                         "origin": _origin(tb)}, frames)
    tb.docs[doc["id"]] = doc
    if doc["id"] not in tb.new_docs:
        tb.new_docs.append(doc["id"])
    return _summary(doc)


def _find_doc(tb, doc_id: str) -> dict | None:
    """按 id 找：这段对话里整理过的 → 菜谱本里的 → id 不对时用最近整理的那份（用户说的一般就是它）。"""
    d = tb.docs.get(doc_id) or from_book(tb, doc_id)
    if not d and tb.docs:
        d = list(tb.docs.values())[-1]
    if d:
        tb.docs[d["id"]] = d
    return d


def update(tb, doc_id: str, answer: str) -> dict:
    doc = _find_doc(tb, doc_id)
    if not doc:
        return {"error": "这段对话里没有正在整理的菜谱（也不在菜谱本里）。请用户把链接 / 视频重新发一次"}
    before = {_key(doc, q): q["text"] for q in doc.get("vague", [])}
    slim = {k: doc[k] for k in ("title", "servings", "cuisine", "tags", "ingredients", "steps", "tips")}
    raw = chat_json(UPDATE.format(doc=json.dumps(slim, ensure_ascii=False), answer=answer), stats=tb.stats,
                    json_mode=True, temperature=0.1, max_tokens=3000)
    frames = [s["frame"] for s in doc["steps"] if s.get("frame")] + ([doc["cover"]] if doc.get("cover") else [])
    # 模型可能把 frame 弄丢：按步骤文字找回原来的配图
    old_frames = {s["text"][:12]: s.get("frame") for s in doc["steps"]}
    for s in raw.get("steps") or []:
        if isinstance(s, dict) and not s.get("frame"):
            s["frame"] = old_frames.get(str(s.get("text", ""))[:12])
    new = normalize({**raw, **{k: doc.get(k) for k in ("id", "source", "author", "cover", "origin")}, "version": (doc.get("version") or 1) + 1,
                     "healthy": None, "resolved": doc.get("resolved") or []}, frames)
    if STOP.search(answer):          # 「其他都清楚了」「别问了」：剩下的按常识估的量就算数
        new["vague"] = []
        new["accepted_estimates"] = True
    after = {_key(new, q) for q in new["vague"]}
    new["resolved"] = (new["resolved"] + [t for k, t in before.items() if k not in after and t not in new["resolved"]])[-12:]
    tb.docs[new["id"]] = new
    if new["id"] not in tb.new_docs:
        tb.new_docs.append(new["id"])
    tb.emit({"type": "note", "text": f'第 {new["version"]} 版：还剩 {len(new["vague"])} 处说不清' if new["vague"] else "全部问清楚了 ✓"})
    return _summary(new)


def healthify(tb, doc_id: str) -> dict:
    doc = _find_doc(tb, doc_id)
    if not doc:
        return {"error": "这段对话里没有正在整理的菜谱（也不在菜谱本里）。请用户把链接 / 视频重新发一次"}
    m = tb.ctx.member()
    who = tb._who(m) + ("，想减脂" if m.get("goal") == "lose" else "") + (f'，健康：{m["health"]}' if m.get("health") else "")
    slim = {k: doc[k] for k in ("title", "servings", "ingredients", "steps")}
    r = chat_json(HEALTHIFY.format(doc=json.dumps(slim, ensure_ascii=False), who=who), stats=tb.stats, json_mode=True,
                  temperature=0.3, max_tokens=1200)
    changes = []
    for c in (r.get("changes") or [])[:4]:
        if isinstance(c, dict) and c.get("from") and c.get("to"):
            changes.append({"from": str(c["from"])[:30], "to": str(c["to"])[:30], "why": str(c.get("why", ""))[:50],
                            "kcal_saved": max(0, round(_num(c.get("kcal_saved")))), "taste_risk": str(c.get("taste_risk", "低"))[:2]})
    from ..agent import safety
    bad = [c for c in changes if safety.check(tb.ctx.kind(m["id"]), m.get("allergies", []), [c["to"]])]
    changes = [c for c in changes if c not in bad]
    before = doc["kcal_per_serving"]
    saved = min(sum(c["kcal_saved"] for c in changes), round(before * 0.6))   # 不可能一道菜省掉六成以上
    doc["healthy"] = {"changes": changes, "kcal_before": before, "kcal_after": max(0, before - saved),
                      "note": str(r.get("why_it_still_tastes_right", ""))[:60]}
    if doc["id"] not in tb.new_docs:
        tb.new_docs.append(doc["id"])
    return {"doc_id": doc["id"], **doc["healthy"]}


def _summary(doc: dict) -> dict:
    return {"doc_id": doc["id"], "title": doc["title"], "servings": doc["servings"], "kcal_per_serving": doc["kcal_per_serving"],
            "ingredients": [f'{i["name"]} {i["amount"]}' for i in doc["ingredients"]], "steps": len(doc["steps"]),
            "still_vague": doc["vague"][:6], "resolved_now": doc.get("resolved", [])[-3:],
            "note": "卡片已经展示给用户（含步骤配图）。still_vague 不为空就挑第一个问（一次只问一个，给 2–4 个选项）；为空就告诉用户整理好了，可以保存到菜谱本。"}


def _origin(tb) -> str:
    """菜谱从哪来：「小红书 @作者」「抖音」「B站」，卡片上显示。"""
    v = tb.ctx.video or {}
    if v.get("source"):
        return str(v["source"])[:24]
    last = tb.history_user[-1] if tb.history_user else ""
    for k in ("小红书", "抖音", "B站"):
        if k in last:
            return k + "笔记" if k == "小红书" and "笔记" in last else k
    return ""


def from_book(tb, rid: str) -> dict | None:
    for d in tb.ctx.my_recipes:
        if d.get("id") == rid:
            return d
    return None


def import_link(tb, text: str) -> dict:
    """App 没拦下来、链接直接发进对话时的兜底：服务器解析分享页，用文案 + 封面 / 笔记图片整理（没有视频画面和配音）。"""
    from . import linkimport
    try:
        info = linkimport.resolve(text)
    except linkimport.LinkError as e:
        return {"error": str(e) + "。也可以在 App 里点「＋ → 粘贴视频链接」，或保存到相册后用「相册视频变菜谱」"}
    import base64
    import httpx
    ids = []
    urls = (info.get("images") or [])[:6] or ([info["cover"]] if info.get("cover") else [])
    with httpx.Client(headers=info.get("headers") or {}, follow_redirects=True, timeout=12) as c:
        for k, u in enumerate(urls):
            try:
                r = c.get(u)
                if r.status_code == 200 and len(r.content) > 2000:
                    from io import BytesIO
                    from PIL import Image
                    im = Image.open(BytesIO(r.content)).convert("RGB")   # 小红书是 webp，统一转成小 jpeg
                    im.thumbnail((768, 768))
                    buf = BytesIO()
                    im.save(buf, "JPEG", quality=80)
                    iid = f"L{k}"
                    tb.ctx.images[iid] = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
                    ids.append(iid)
            except Exception:  # noqa: BLE001  图下载 / 解码失败就只用文案
                pass
    tb.emit({"type": "note", "text": f'{info["platform"]}：读了文案' + (f"和 {len(ids)} 张图" if ids else "")})
    caption = f'{info.get("title", "")}\n{info.get("text", "")}'.strip()
    tb.history_user.append(f'把这篇{info["platform"]}内容整理成菜谱。文案：{caption}')
    res = extract(tb, "photo", caption[:1500], "", ids)
    if "doc_id" in res:
        d = tb.docs[res["doc_id"]]
        d["origin"] = info["platform"] + (f' @{info["author"]}' if info.get("author") else "")
        if info.get("video"):
            res["note"] += "（这是视频，这次只看了文案和封面；想按视频画面和配音整理更准，请在 App 里点「＋ → 粘贴视频链接」）"
    return res
