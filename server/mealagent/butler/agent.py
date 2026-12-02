"""管家 agent 主循环：流式 function calling（ReAct），把每一步推给 App。

事件（每个都是一个 JSON，服务器用 SSE 发出）：
  {"type": "text", "delta": "…"}                         回答文字（流式）
  {"type": "step", "id", "tool", "icon", "label", "status": "running"|"done"|"error", "detail"}
  {"type": "note", "step", "text"}                       工具内部的进度（检索到几张参考图、第几次校验）
  {"type": "action", "action": {...}}                    App 直接执行的小动作（记住一件事、更新冰箱），带撤销
  {"type": "card", "card": {...}}                        结构化卡片：记录草稿 / 菜谱 / 菜单推荐 / 一周菜单 / 表格 / 安全 / 购物 / 出处
  {"type": "memo", "text"}                               给下一轮用的隐藏备注（卡片内容摘要），App 原样带回来 → 服务器无状态
  {"type": "done", "stats": {...}}
  {"type": "error", "message"}
"""
from __future__ import annotations

import contextvars
import datetime as dt
import json
import queue
import re
import threading
import time
from typing import Iterator

from .. import config
from ..llm import client
from ..schema import RunStats
from . import prompts
from .context import Ctx
from .tools import LABELS, SCHEMAS, Turn, summarize

MAX_STEPS = 8
REF = re.compile(r"\[\[([A-Z]{1,2}\d{1,3}[a-z]?)\]\]")
MEMO = re.compile(r"〔draft (D[0-9a-f]{5})〕(\{.*?\})〔/draft〕", re.S)
DOC = re.compile(r"〔recipe (K[0-9a-f]{5})〕(\{.*?\})〔/recipe〕", re.S)
WEEKDAY = "一二三四五六日"


def _calendar(d: dt.date) -> str:
    """把「上周三」「下周一」这种相对日期直接算好给模型，模型自己数日子经常差一天。"""
    mon = d - dt.timedelta(days=d.isoweekday() - 1)
    week = lambda start: " ".join(f"周{WEEKDAY[i]}={(start + dt.timedelta(days=i)).isoformat()}" for i in range(7))
    return f"上周：{week(mon - dt.timedelta(days=7))}；本周：{week(mon)}；下周：{week(mon + dt.timedelta(days=7))}"


def _system(ctx: Ctx, user_text: str) -> str:
    m = ctx.member()
    mem = ctx.relevant_memories(user_text)
    d = dt.date.fromisoformat(ctx.today)
    return prompts.SYSTEM.format(
        today=ctx.today, weekday="周" + WEEKDAY[d.isoweekday() - 1] + "；" + _calendar(d), now=ctx.now,
        who=f'{m.get("name") or "我"}（id={m["id"]}）', today_status=ctx.today_status(),
        fridge="、".join(ctx.fridge) if ctx.fridge else "（没有登记）", members=ctx.describe_members(),
        memories="\n".join(f'- [{x.get("id", "")}] {x["text"]}' for x in mem) if mem else "（还没有）",
        taste=ctx.taste_line(),
        book="\n".join(f'- {r.get("id")} {r.get("title")}' + (f'（{r["author"]}的）' if r.get("author") else "") for r in ctx.my_recipes[:40]) or "（还没有）")


def _history(body: dict) -> tuple[list[dict], dict]:
    """App 发来的对话历史 → 模型消息。助手消息后面带着上一轮的 memo（卡片摘要），从里面恢复记录草稿和整理中的菜谱。"""
    msgs, drafts = [], {}
    raw = body.get("messages", [])[-24:]
    for n, x in enumerate(raw):
        role, text = x.get("role"), str(x.get("content") or "")
        if role not in ("user", "assistant") or not text.strip():
            continue
        if role == "assistant":
            for pat in (MEMO, DOC):
                for did, js in pat.findall(text):
                    try:
                        drafts[did] = json.loads(js)
                    except json.JSONDecodeError:
                        pass
            text = MEMO.sub(lambda mm: f"〔记录卡片 {mm.group(1)}〕", text)
            text = DOC.sub(lambda mm: f"〔菜谱草稿 {mm.group(1)}〕", text)
        if role == "user" and n == len(raw) - 1 and body.get("video"):
            text += f'\n[附视频 {round(float(body["video"].get("duration") or 0))} 秒，手机已转写配音、截了 {len(body["video"].get("frames") or [])} 张关键帧]'
        for iid in x.get("image_ids") or []:
            text += f"\n[附图 image_id={iid}]"
        msgs.append({"role": role, "content": text[:6000]})
    return msgs, drafts


CLAIMS = [   # (话术, 这一轮应该出现的卡片 / 动作)
    (re.compile(r"(点|在)(一下)?(下面的?|上面的?)?卡片(上|里)?.{0,6}(确认|删除|保存|记下|看)|卡片(上|里)(点|确认)"), lambda t: bool(t.cards or t.new_drafts or t.new_docs)),
    (re.compile(r"〔(记录卡片|菜谱草稿)[^〕]*〕|卡片(已经?)?(生成|出来|更新|改好)"), lambda t: bool(t.cards or t.new_drafts or t.new_docs)),
    (re.compile(r"(好[，,]\s*|已经?|帮你)[^，。！\n]{0,8}(改成|改为|改好|更新)(?![^。\n]{0,12}[吗？?])"), lambda t: bool(t.cards or t.new_drafts or t.new_docs or t.actions)),
    # 「我再帮你改成两碗」：这一轮已经说完了，答应的事却没做 → 一定是空话（「要不要我再改？」这种问句不算）
    (re.compile(r"(?<!要不要)(?<!需要的话)(?<!如果)我(再|这就|马上|来)(帮你)?(改|调|更新|重新估)[^。？?！\n]{0,10}(?=[。！\n]|$)"),
     lambda t: bool(t.actions or t.cards or t.new_drafts or t.new_docs), "offer_ok"),
    (re.compile(r"(已经?|帮你)(删|删除)(掉|了)"), lambda t: any(c["kind"] == "confirm" for c in t.cards)),
    (re.compile(r"提醒(已经?)?(设|定)好|(已经?|帮你)设(了|好)(一个)?提醒"), lambda t: any(a.get("kind") == "notify" for a in t.actions)),
    (re.compile(r"(已经?|帮你)(加|放)(进|到|入)(了)?购物清单"), lambda t: any(c["kind"] == "shopping" for c in t.cards)),
]


OFFER = re.compile(r"要是|如果|的话|跟我说|告诉我|说一声|需要|想要|可以让我")   # 「要是不止一半，跟我说一声，我再调」是条件句，不是答应了没做


def _unbacked_claims(text: str, turn: Turn) -> list[str]:
    out = []
    for pat, ok, *flag in CLAIMS:
        for m in pat.finditer(text or ""):
            sentence = re.split(r"[。！？?!\n]", (text or "")[:m.start()])[-1]
            if ok(turn) or (flag and OFFER.search(sentence)):
                continue
            out.append(m.group(0))
            break
    return out


def _memo(turn: Turn, final: str) -> str:
    parts = []
    for did in turn.new_drafts:
        d = turn.drafts[did]
        keep = {k: d[k] for k in ("id", "member_id", "slot", "date", "title", "emoji", "cuisine", "methods", "flags", "foods",
                                  "kcal", "protein", "carbs", "fat", "fiber", "comment", "question", "image_id", "source")}
        parts.append(f"〔draft {did}〕{json.dumps(keep, ensure_ascii=False)}〔/draft〕")
    for kid in turn.new_docs:
        parts.append(f"〔recipe {kid}〕{json.dumps(turn.docs[kid], ensure_ascii=False)}〔/recipe〕")
    for rid in dict.fromkeys(REF.findall(final)):
        if rid in turn.recipes:
            parts.append(f"〔菜谱 {rid} {turn.recipes[rid]['title']}〕")
    for c in turn.cards:
        if c["kind"] == "plan":
            parts.append("〔一周菜单 " + "；".join(f'{r["weekday"]} {r["title"]}[{r["recipe_id"]}]' for r in c["rows"]) + "〕")
        if c["kind"] == "journal":
            parts.append(f'〔手账设计 {c["date"]} {c["style"]}：{c["title"]}｜{c["caption"]}〕')
        if c["kind"] == "occasion":
            parts.append("〔聚餐方案 " + "、".join(f'{d["title"]}[{d["recipe_id"]}]' for d in c["dishes"]) + "〕")
        if c["kind"] == "menu":
            parts.append("〔菜单推荐 " + "、".join(p["name"] for p in c["picks"]) + "〕")
    if turn.table:
        parts.append(f'〔查询 {turn.table["sql"]}〕')
    return "\n".join(parts)


def _cards(turn: Turn, final: str) -> list[dict]:
    cards = []
    for did in turn.new_drafts:
        cards.append({"kind": "meal", **turn.drafts[did]})
    for kid in turn.new_docs:
        cards.append({**turn.docs[kid], "kind": "recipe_doc"})
    order = {"journal": 0, "occasion": 1, "menu": 2, "plan": 3}
    cards += sorted([c for c in turn.cards if c["kind"] in order], key=lambda c: order[c["kind"]])
    refs = list(dict.fromkeys(REF.findall(final)))
    plan_ids = {r["recipe_id"] for c in turn.cards if c["kind"] == "plan" for r in c["rows"]}
    for rid in refs:
        if rid.startswith("R") and rid not in plan_ids:
            c = turn.recipe_card(rid)
            if c:
                cards.append(c)
    if turn.table:
        cards.append(turn.table)
    cards += [c for c in turn.cards if c["kind"] in ("nearby", "takeout", "safety", "shopping", "confirm", "share")]
    cites = [turn.guides[g] for g in refs if g in turn.guides]
    if not cites and turn.guides:   # 查了指南但正文忘了标编号：仍然给出处
        cites = list(turn.guides.values())[:3]
    if cites:
        cards.append({"kind": "sources", "items": [{"id": c["id"], "title": c["title"], "text": c["text"], "source": c["source"],
                                                    "url": c.get("url", "")} for c in cites]})
    return cards


def _stream_llm(messages: list, stats: RunStats, tools: list | None, force: str | None = None):
    """流式调用：边生成边把文字吐出来；工具调用的参数分片拼起来。force：这一步必须调用的工具。"""
    t = time.time()
    kw = {"tools": tools, "tool_choice": {"type": "function", "function": {"name": force}} if force else "auto"} if tools else {}
    resp = client().chat.completions.create(
        model=config.DEEPSEEK_MODEL, messages=messages, temperature=0.4, max_tokens=1800, stream=True,
        stream_options={"include_usage": True}, extra_body={"thinking": {"type": "disabled"}}, **kw)
    calls: dict[int, dict] = {}
    held, leaked = "", None     # DeepSeek 偶尔把工具调用用它自己的标记（<｜DSML｜…>）写进正文：拦下来，不让用户看到
    for ch in resp:
        if ch.usage:
            stats.input_tokens += ch.usage.prompt_tokens or 0
            stats.output_tokens += ch.usage.completion_tokens or 0
        if not ch.choices:
            continue
        d = ch.choices[0].delta
        if d.content:
            if leaked is not None:
                leaked += d.content
            else:
                out, held, leaked = _hold_markup(held + d.content)
                if out:
                    yield "text", out
        for tc in d.tool_calls or []:
            c = calls.setdefault(tc.index, {"id": "", "name": "", "args": ""})
            if tc.id:
                c["id"] = tc.id
            if tc.function and tc.function.name:
                c["name"] += tc.function.name
            if tc.function and tc.function.arguments:
                c["args"] += tc.function.arguments
    if held and leaked is None:
        yield "text", held
    stats.llm_calls += 1
    stats.seconds += time.time() - t
    out = [calls[i] for i in sorted(calls)]
    if leaked and not out:
        out = _dsml_calls(leaked)
    yield "calls", out


def _hold_markup(buf: str) -> tuple[str, str, str | None]:
    """返回 (可以发给用户的文字, 先扣着的尾巴, 漏出来的工具调用标记)。「<」后面跟着 DSML / ｜ 就是标记。"""
    out = ""
    while True:
        i = buf.find("<")
        if i < 0:
            out += buf
            keep = out.rstrip()            # 结尾的空行也先扣着：后面可能紧跟着标记
            return keep, out[len(keep):], None
        out, buf = out + buf[:i], buf[i:]
        if len(buf) < 12:
            keep = out.rstrip()
            return keep, out[len(keep):] + buf, None
        if "DSML" in buf[:12] or buf.startswith("<｜"):
            return out.rstrip(), "", buf
        out, buf = out + buf[0], buf[1:]


def _dsml_calls(raw: str) -> list[dict]:
    calls = []
    for n, m in enumerate(re.finditer(r'invoke name="([\w_]+)"\s*>(.*?)(?=<[^>]*invoke name=|$)', raw, re.S)):
        args = {}
        for p in re.finditer(r'parameter name="([\w_]+)"(?:\s+string="(true|false)")?\s*>(.*?)</[^>]*parameter>', m.group(2), re.S):
            v = p.group(3).strip()
            if p.group(2) == "false":
                try:
                    v = json.loads(v)
                except ValueError:
                    pass
            args[p.group(1)] = v
        calls.append({"id": f"dsml{n}", "name": m.group(1), "args": json.dumps(args, ensure_ascii=False)})
    return calls


def run(body: dict) -> Iterator[dict]:
    t0 = time.time()
    stats = RunStats()
    ctx = Ctx.from_request(body.get("context") or {}, body.get("images") or {})
    ctx.video = body.get("video") or {}
    hist, prior = _history(body)
    if not hist or hist[-1]["role"] != "user":
        yield {"type": "error", "message": "没有收到你的消息"}
        return
    q: queue.Queue = queue.Queue()
    current = {"step": None}

    def emit(ev: dict):
        if ev.get("type") == "note":
            ev["step"] = current["step"]
        q.put(ev)

    # 采访中：最近一次「【录家传菜谱】…讲的人：妈妈」之后，用户这句是「妈妈：…」（采访页发的格式）。
    # 采访结束回到普通聊天（「午饭吃了…」）就不再强制整理菜谱
    marker = next((m["content"] for m in reversed(hist) if m["role"] == "user" and m["content"].startswith("【录家传菜谱】")), "")
    who = (re.search(r"讲的人：(\S+)", marker) or [None, ""])[1] if marker else ""
    interview = bool(who) and hist[-1]["content"].startswith(who + "：")
    turn = Turn(ctx, stats, emit, {k: v for k, v in prior.items() if k.startswith("D")},
                {k: v for k, v in prior.items() if k.startswith("K")}, [m["content"] for m in hist if m["role"] == "user"],
                [(m["role"], m["content"]) for m in hist])
    msgs = [{"role": "system", "content": _system(ctx, hist[-1]["content"])}] + hist
    final = ""
    reflected = False
    try:
        for step in range(MAX_STEPS + 1):
            tools = SCHEMAS if step < MAX_STEPS else None
            text, calls = "", []
            # 录家传菜谱：长辈每说一段，先把整段对话重新整理成菜谱（卡片跟着长出来），再让模型追问
            force = "extract_recipe" if step == 0 and interview else None
            for kind, val in _stream_llm(msgs, stats, tools, force):
                if kind == "text":
                    text += val
                    yield {"type": "text", "delta": val}
                else:
                    calls = val
            assistant = {"role": "assistant", "content": text}
            if calls:
                assistant["tool_calls"] = [{"id": c["id"] or f"call{step}{i}", "type": "function",
                                            "function": {"name": c["name"], "arguments": c["args"] or "{}"}} for i, c in enumerate(calls)]
            msgs.append(assistant)
            final += text
            if not calls:
                # 自检：嘴上说做了（「点卡片确认」「已删除」「提醒设好了」），实际没调用对应工具 → 提醒它补上，再来一轮
                miss = _unbacked_claims(text, turn) if step < MAX_STEPS - 1 else []
                if miss and reflected:   # 提醒过一次还是只说不做：如实告诉用户，不让一句假话留在界面上
                    warn = "\n（刚才这一步其实没有执行成功，你可以再说一次，或者在 App 里手动操作。）"
                    yield {"type": "text", "delta": warn}
                    final += warn
                    break
                if miss:
                    reflected = True
                    msgs.append({"role": "system", "content": "检查：你刚才说「" + "、".join(miss) + "」，但这一轮没有调用对应的工具，"
                                 "用户看不到卡片、也什么都没发生。现在立刻调用正确的工具把这件事做了（不要重复刚才的话，做完一句话说明）；"
                                 "如果确实做不到，就直说做不到。"})
                    if text and not text.endswith("\n"):
                        yield {"type": "text", "delta": "\n"}
                        final += "\n"
                    continue
                break
            if text and not text.endswith("\n"):
                yield {"type": "text", "delta": "\n"}
                final += "\n"
            for c in assistant["tool_calls"]:
                name = c["function"]["name"]
                try:
                    args = json.loads(c["function"]["arguments"] or "{}")
                except json.JSONDecodeError:
                    args = {}
                icon, label = LABELS.get(name, ("🔧", name))
                sid = c["id"]
                current["step"] = sid
                yield {"type": "step", "id": sid, "tool": name, "icon": icon, "label": label, "status": "running", "detail": ""}
                # 工具在后台线程跑，期间把它发出的进度（note / action）实时转发
                box: dict = {}

                def work():
                    try:
                        box["res"] = turn.call(name, args)
                    except Exception as e:  # noqa: BLE001  工具出错交给模型处理
                        box["res"] = {"error": f"{type(e).__name__}: {e}"}
                    finally:
                        q.put(None)

                th = threading.Thread(target=contextvars.copy_context().run, args=(work,), daemon=True)   # 带上这一轮的 Key
                th.start()
                while True:
                    ev = q.get()
                    if ev is None:
                        break
                    yield ev
                res = box.get("res")
                err = isinstance(res, dict) and bool(res.get("error"))
                yield {"type": "step", "id": sid, "tool": name, "icon": icon, "label": label, "status": "error" if err else "done",
                       "detail": summarize(name, args, res)}
                msgs.append({"role": "tool", "tool_call_id": sid, "content": json.dumps(res, ensure_ascii=False, default=str)[:8000]})
        for c in _cards(turn, final):
            yield {"type": "card", "card": c}
        memo = _memo(turn, final)
        if memo:
            yield {"type": "memo", "text": memo}
        yield {"type": "done", "stats": {"seconds": round(time.time() - t0, 1), "llm_calls": stats.llm_calls,
                                         "tokens": stats.input_tokens + stats.output_tokens,
                                         "cost_usd": round(stats.cost_usd(config.PRICE_INPUT_PER_M, config.PRICE_OUTPUT_PER_M), 5)}}
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        name = type(e).__name__
        if name == "AuthenticationError":
            msg = "DeepSeek API Key 不对或已失效，去「设置 → DeepSeek AI 识别」里检查一下"
        elif getattr(e, "status_code", None) == 402 or "Insufficient Balance" in str(e):
            msg = "DeepSeek 账户余额用完了，去 platform.deepseek.com 充值后就能继续用"
        elif name in ("RateLimitError",):
            msg = "DeepSeek 余额不足或请求太频繁，稍后再试"
        elif name in ("APIConnectionError", "APITimeoutError"):
            msg = "连不上 DeepSeek，检查一下网络再试"
        else:
            msg = f"{name}: {e}"
        yield {"type": "error", "message": msg}
