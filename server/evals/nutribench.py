"""公开基准 NutriBench：从一句话的餐食描述估算营养（UCSB，ICLR 2025，CC BY-NC-SA 4.0）。
https://huggingface.co/datasets/dongx1997/NutriBench   论文 arXiv:2407.12843

数据：v1 共 11,857 条描述（论文用的版本），来自美国 WWEIA 和 FAO/WHO GIFT 的真实膳食记录，人工核验，
标注了碳水、蛋白质、脂肪和热量。serving_type = metric（克数）或 natural（"一杯""一片"这类家常量词）。
论文主指标：碳水 Acc@7.5（估算值和真值相差不超过 ±7.5 g 的比例）。论文里最好的是 GPT-4o + CoT，66.82%。

同一个模型（DeepSeek）、同一批题，只换方法：
  base   论文的 Base：直接让模型给出整餐的营养
  cot    论文的 CoT：先逐项列出、再相加（模型自己算）
  app    App 现在「一句话记一餐」用的提示词（prompts.ESTIMATE，逐项估算，程序相加）
  tool   新方法：模型只做「拆分 + 份量」和「从数据库候选里选对食物」，营养数据来自 USDA 数据库
         （BM25 + 向量混合检索，RRF 融合），每项营养 = 克数 × 每 100 g 含量，由程序算，不让模型做算术

运行：python -m evals.nutribench --set sample|dev|full --variants base cot tool tool2 hybrid
结果：results/nutribench_<n>.json（汇总 + 配对 bootstrap 95% CI）；results/raw/nutribench_<variant>.jsonl（逐条，可续跑）
"""
from __future__ import annotations

import argparse
import json
import random
import re
import time
import traceback
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np

from mealagent import config
from mealagent.config import DATA_DIR, RESULTS_DIR
from mealagent.llm import chat_json
from mealagent.schema import RunStats

DATASET = "dongx1997/NutriBench"
CONFIG = "v1"
CACHE = DATA_DIR / "nutribench" / f"{CONFIG}.jsonl"
KEYS = ["carb", "protein", "fat", "energy"]
SEED = 42


# ---------------- 数据 ----------------
def _get(url: str, tries: int = 5):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "meal-agent-eval"})
            return json.loads(urllib.request.urlopen(req, timeout=60).read())
        except Exception:  # noqa: BLE001
            if i == tries - 1:
                raise
            time.sleep(2 * (i + 1))


SPLITS = ["wweia_meal_metric", "wweia_meal_natural", "who_meal_metric", "who_meal_natural"]   # v1 = 论文的 11,857 条


def load() -> list[dict]:
    """直接下载仓库里的 4 个 parquet 文件（约 0.9 MB），比逐页调 datasets-server 稳（后者会 429 限流）。"""
    if not CACHE.exists():
        import io
        import pandas as pd
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        rows = []
        for sp in SPLITS:
            url = f"https://huggingface.co/datasets/{DATASET}/resolve/main/{CONFIG}/{sp}-00000-of-00001.parquet"
            print(f"下载 {url}")
            req = urllib.request.Request(url, headers={"User-Agent": "meal-agent-eval"})
            df = pd.read_parquet(io.BytesIO(urllib.request.urlopen(req, timeout=120).read()))
            src, _, st = sp.split("_")
            for i, r in enumerate(df.to_dict("records")):
                rows.append({"idx": f"{sp}:{i}", "source": src, "serving_type": st, "meal_description": str(r["meal_description"]),
                             **{k: float(r[k]) for k in KEYS}})
        with open(CACHE, "w") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        print(f"共 {len(rows)} 条")
    return [json.loads(l) for l in CACHE.read_text().splitlines()]


def sample(rows: list[dict], n: int, n_who: int) -> tuple[list[dict], set, set]:
    """A：全集随机 n 条（和论文同分布，可以对照论文成绩）；
    B：只从 FAO/WHO GIFT 来源（非美国）里随机 n_who 条。美国那部分的标注本身来自 USDA 数据库，
       而 tool 方法查的也是 USDA 数据库，所以 B 才是和标注来源无关的公平检验。"""
    rows = sorted(rows, key=lambda r: r["idx"])
    a = random.Random(SEED).sample(rows, min(n, len(rows)))
    who = [r for r in rows if r["source"] == "who"]
    b = random.Random(SEED + 1).sample(who, min(n_who, len(who)))
    items = {r["idx"]: r for r in a + b}
    return list(items.values()), {r["idx"] for r in a}, {r["idx"] for r in b}


# ---------------- 方法 ----------------

BASE = """For the given query including a meal description, calculate the amount of carbohydrates, protein and fat in grams and the energy in kcal.
Query: {q}
Answer with only a JSON object: {{"carb": number, "protein": number, "fat": number, "energy": number}}"""

COT = """For the given query including a meal description, think step by step: list every food item with its amount and estimate its carbohydrates, protein, fat (grams) and energy (kcal); then add them up.
Query: {q}
Answer with only a JSON object: {{"items": [{{"food": "...", "amount": "...", "carb": number, "protein": number, "fat": number, "energy": number}}], "carb": total, "protein": total, "fat": total, "energy": total}}"""

PARSE = """Split this meal description into individual food items. For each item give:
- "query": a short USDA-style search phrase for the food as eaten, e.g. "rice, white, cooked", "milk, whole", "sweet potato, boiled" (keep the cooking state and key qualifiers, drop brand names)
- "amount": the amount exactly as written (e.g. "126 grams", "1 cup", "2 slices")
- "grams": the weight in grams if written in grams/kg/ml, otherwise null
Meal: {q}
Answer with only JSON: {{"items": [{{"query": "...", "amount": "...", "grams": number or null}}]}}"""

PICK = """Match each food item to the best entry in a nutrition database and decide how many grams were eaten.

{blocks}

Rules:
- Choose the candidate that best matches the food AND its preparation (raw vs cooked, with/without skin, whole vs skim...). If none is close, set "id" to null and give your own per-100g estimate in "per100g".
- grams: if the amount is already in grams use it; for household measures (cup, slice, piece, tbsp...) use the candidate's portion weights when one matches, otherwise estimate.
Answer with only JSON: {{"items": [{{"n": item number, "id": candidate id or null, "grams": number, "per100g": null or {{"carb": g, "protein": g, "fat": g, "energy": kcal}}}}]}}"""


def _num(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        m = re.search(r"-?\d+(\.\d+)?", str(x or ""))
        return float(m.group()) if m else 0.0


def _totals(obj: dict) -> dict:
    return {k: round(_num(obj.get(k)), 1) for k in KEYS}


def run_base(q: str, stats: RunStats) -> dict:
    return {"pred": _totals(chat_json(BASE.format(q=q), stats=stats, json_mode=True, temperature=0))}


def run_cot(q: str, stats: RunStats) -> dict:
    r = chat_json(COT.format(q=q), stats=stats, json_mode=True, temperature=0)
    return {"pred": _totals(r), "items": r.get("items", [])}


def run_app(q: str, stats: RunStats) -> dict:
    from mealagent.butler import prompts
    from mealagent.butler.tools import CUISINES, GROUPS
    p = prompts.ESTIMATE.format(who="成年人", text=q, memories="", similar="", cuisines="/".join(CUISINES), groups=" ".join(GROUPS))
    r = chat_json(p, stats=stats, system="你是一位细心的注册营养师。你总是只输出一个 JSON 对象。", json_mode=True, temperature=0)
    foods = [f for f in r.get("foods", []) if isinstance(f, dict)]
    pred = {"carb": sum(_num(f.get("carbs")) for f in foods), "protein": sum(_num(f.get("protein")) for f in foods),
            "fat": sum(_num(f.get("fat")) for f in foods), "energy": sum(_num(f.get("kcal")) for f in foods)}
    if not foods:   # 和 App 一致：没有逐项就用整餐合计
        pred = {"carb": _num(r.get("carbs")), "protein": _num(r.get("protein")), "fat": _num(r.get("fat")), "energy": _num(r.get("kcal"))}
    return {"pred": {k: round(v, 1) for k, v in pred.items()}, "foods": [(f.get("name"), f.get("grams")) for f in foods]}


def _fmt_cand(c: dict) -> str:
    p = c["per100g"]
    por = "; ".join(f'{x["desc"]}={x["g"]:g}g' for x in c.get("portions", [])[:4])
    return (f'  [{c["id"]}] {c["desc"]} | per 100 g: carb {p["carbs"]:g}, protein {p["protein"]:g}, fat {p["fat"]:g}, {p["kcal"]:g} kcal'
            + (f" | portions: {por}" if por else ""))


def run_tool(q: str, stats: RunStats, k: int = 6) -> dict:
    from mealagent.rag.fndds import index
    items = [x for x in chat_json(PARSE.format(q=q), stats=stats, json_mode=True, temperature=0).get("items", [])
             if isinstance(x, dict) and x.get("query")]
    if not items:
        return {"pred": None}
    cands = index().search([str(x["query"]) for x in items], k=k)
    blocks = "\n\n".join(f'Item {i + 1}: {x["query"]} — amount: {x.get("amount")}' + (f' (= {x["grams"]} g)' if x.get("grams") else "")
                         + "\n" + "\n".join(_fmt_cand(c) for c in cs) for i, (x, cs) in enumerate(zip(items, cands)))
    pick = chat_json(PICK.format(blocks=blocks), stats=stats, json_mode=True, temperature=0)
    by_id = {c["id"]: c for cs in cands for c in cs}
    tot = {k_: 0.0 for k_ in KEYS}
    used = []
    for p in pick.get("items", []):
        if not isinstance(p, dict):
            continue
        g = _num(p.get("grams"))
        i = int(_num(p.get("n"))) - 1
        if g <= 0 and 0 <= i < len(items) and items[i].get("grams"):
            g = _num(items[i]["grams"])
        c = by_id.get(int(_num(p.get("id")))) if p.get("id") not in (None, "", "null") else None
        if c:
            per = {"carb": c["per100g"]["carbs"], "protein": c["per100g"]["protein"], "fat": c["per100g"]["fat"], "energy": c["per100g"]["kcal"]}
        else:
            per = {k_: _num((p.get("per100g") or {}).get(k_)) for k_ in KEYS}
        for k_ in KEYS:
            tot[k_] += g * per[k_] / 100   # 算术交给程序
        used.append([items[i]["query"] if 0 <= i < len(items) else "?", c["desc"] if c else None, round(g, 1)])
    return {"pred": {k_: round(v, 1) for k_, v in tot.items()}, "used": used}


# ---------------- 改进版（只在调试集上改过，见 --set dev） ----------------
PARSE2 = """Split this meal description into the foods that were eaten.
Rules:
- A prepared or mixed dish that a nutrition database lists as ONE food (sandwich, burger, pizza, burrito, calzone, lasagna, casserole, stew, curry, fried rice, noodle soup, salad with dressing, smoothie, porridge...) stays ONE item. Describe it fully, e.g. "sandwich, roast beef and cheese, on white bread". Never split it into parts and never drop a part (the bread of a sandwich, the dressing of a salad).
- List foods separately only when the description lists them separately.
- "query": a USDA FNDDS-style English phrase naming the food and its form/preparation (e.g. "rice, white, cooked", "sweet potato, boiled, without skin", "tea, iced, black, unsweetened"), even if the meal is written in another language.
- "amount": the amount as written. "grams": the weight in grams if written in g/kg/ml (ml of a drink ≈ g), otherwise null.
Meal: {q}
Answer with only JSON: {{"items": [{{"query": "...", "amount": "...", "grams": number or null}}]}}"""

PICK2 = """Match each food item to a nutrition-database entry and decide how many grams were eaten.

{blocks}

Rules:
- "match": "exact" if a candidate is the same food and preparation; "close" if it is nutritionally very similar; "none" if no candidate is close. For "none", set "id" to null and give your own best per-100g values in "per100g".
- "grams": if the amount is given in grams use it. For household measures (cup, slice, piece, sandwich, bowl, tbsp, small/medium/large...) use the chosen candidate's matching portion weight × the count. If the amount is vague ("a sandwich", "a large drink"), use the candidate's portion for one such serving.
Answer with only JSON: {{"items": [{{"n": item number, "id": candidate id or null, "match": "exact|close|none", "grams": number, "per100g": null or {{"carb": g, "protein": g, "fat": g, "energy": kcal}}}}]}}"""


def _fmt_cand2(c: dict) -> str:
    p = c["per100g"]
    por = "; ".join(f'{x["desc"]}={x["g"]:g}g' for x in c.get("portions", [])[:8])
    return (f'  [{c["id"]}] {c["desc"]} | per 100 g: carb {p["carbs"]:g}, protein {p["protein"]:g}, fat {p["fat"]:g}, {p["kcal"]:g} kcal'
            + (f" | portions: {por}" if por else ""))


PARSE3 = PARSE2.replace(
    'Answer with only JSON: {{"items"',
    '- "fraction": the share of everything listed that this person actually ate (e.g. 1/3 if a recipe serves 3 and they ate one serving; 1 if they ate all of it).\n'
    'Answer with only JSON: {{"fraction": number, "items"')


def run_tool3(q: str, stats: RunStats) -> dict:
    """v2 + 按份数折算：菜谱写的是整道菜的用料、只吃了其中一份时，程序按比例折算（中文菜谱测试用）。"""
    return run_tool2(q, stats, parse=PARSE3)


def run_tool2(q: str, stats: RunStats, k: int = 8, parse: str = PARSE2) -> dict:
    from mealagent.rag.fndds import index
    parsed = chat_json(parse.format(q=q), stats=stats, json_mode=True, temperature=0)
    frac = _num(parsed.get("fraction")) if parse is not PARSE2 else 1.0
    frac = frac if 0 < frac <= 1 else 1.0
    items = [x for x in parsed.get("items", []) if isinstance(x, dict) and x.get("query")]
    if not items:
        return {"pred": None}
    cands = index().search([str(x["query"]) for x in items], k=k)
    blocks = "\n\n".join(f'Item {i + 1}: {x["query"]} — amount: {x.get("amount")}' + (f' (= {x["grams"]} g)' if x.get("grams") else "")
                          + "\n" + "\n".join(_fmt_cand2(c) for c in cs) for i, (x, cs) in enumerate(zip(items, cands)))
    pick = chat_json(PICK2.format(blocks=blocks), stats=stats, json_mode=True, temperature=0)
    by_id = {c["id"]: c for cs in cands for c in cs}
    tot = {k_: 0.0 for k_ in KEYS}
    used, matches = [], []
    for p in pick.get("items", []):
        if not isinstance(p, dict):
            continue
        g = _num(p.get("grams"))
        i = int(_num(p.get("n"))) - 1
        if g <= 0 and 0 <= i < len(items) and items[i].get("grams"):
            g = _num(items[i]["grams"])
        c = by_id.get(int(_num(p.get("id")))) if p.get("id") not in (None, "", "null") else None
        if c:
            per = {"carb": c["per100g"]["carbs"], "protein": c["per100g"]["protein"], "fat": c["per100g"]["fat"], "energy": c["per100g"]["kcal"]}
        else:
            per = {k_: _num((p.get("per100g") or {}).get(k_)) for k_ in KEYS}
        for k_ in KEYS:
            tot[k_] += g * per[k_] / 100
        m = str(p.get("match") or ("none" if not c else "close"))
        matches.append(m)
        used.append([items[i]["query"] if 0 <= i < len(items) else "?", c["desc"] if c else None, round(g, 1), m])
    if not used:
        return {"pred": None}
    return {"pred": {k_: round(v * frac, 1) for k_, v in tot.items()}, "used": used, "matches": matches, "fraction": frac}


def hybrid(tool: dict, cot: dict) -> dict:
    """数据库对得上（每一项都是 exact / close）就信程序算的；有对不上的就和逐项推理取平均。不增加模型调用。"""
    tp, cp = tool.get("pred"), cot.get("pred")
    if not tp:
        return {"pred": cp, "route": "cot"}
    if not cp:
        return {"pred": tp, "route": "tool"}
    if all(m in ("exact", "close") for m in tool.get("matches") or ["none"]):
        return {"pred": tp, "route": "tool"}
    return {"pred": {k: round((tp[k] + cp[k]) / 2, 1) for k in KEYS}, "route": "avg"}


VARIANTS = {"base": run_base, "cot": run_cot, "app": run_app, "tool": run_tool, "tool2": run_tool2, "tool3": run_tool3}
LABEL = {"base": "论文 Base（直接估算）", "cot": "论文 CoT（逐项 + 模型相加）", "app": "App 现有提示词（逐项 + 程序相加）",
         "tool": "检索 USDA 数据库 + 程序计算（新）", "tool2": "检索 + 计算 v2（整道菜不拆 + 份量表 + 匹配度）",
         "tool3": "检索 + 计算 v2 + 按份数折算", "hybrid": "v2 + 匹配度路由（对不上就和 CoT 取平均）",
         "hybrid3": "v2 折算版 + 匹配度路由"}


# ---------------- 跑 ----------------
def run_variant(name: str, items: list[dict], workers: int, tag: str = "") -> dict[int, dict]:
    raw = RESULTS_DIR / "raw" / f"nutribench_{tag or CONFIG}_{name}.jsonl"
    raw.parent.mkdir(parents=True, exist_ok=True)
    done = {}
    if raw.exists():
        for l in raw.read_text().splitlines():
            r = json.loads(l)
            done[r["idx"]] = r
    todo = [x for x in items if x["idx"] not in done]
    if todo:
        print(f"[{name}] 还要跑 {len(todo)} 条")

    def one(x):
        st, t = RunStats(), time.time()
        try:
            out = VARIANTS[name](x["meal_description"], st)
        except Exception as e:  # noqa: BLE001
            out = {"pred": None, "error": f"{type(e).__name__}: {e}"}
            if "402" in str(e) or "Insufficient Balance" in str(e):
                raise
            traceback.print_exc()
        return {"idx": x["idx"], **out, "secs": round(time.time() - t, 2), "calls": st.llm_calls,
                "cost": round(st.cost_usd(config.PRICE_INPUT_PER_M, config.PRICE_OUTPUT_PER_M), 6)}

    with open(raw, "a") as f, ThreadPoolExecutor(workers) as ex:
        futs = [ex.submit(one, x) for x in todo]
        for i, fu in enumerate(as_completed(futs), 1):
            r = fu.result()
            done[r["idx"]] = r
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
            f.flush()
            if i % 500 == 0 or i == len(todo):
                print(f"[{name}] {i}/{len(todo)}")
    return done


def _boot(diff: np.ndarray, b: int = 2000) -> list[float]:
    rng = np.random.default_rng(SEED)
    means = [diff[rng.integers(0, len(diff), len(diff))].mean() for _ in range(b)]
    return [round(float(np.percentile(means, 2.5)), 4), round(float(np.percentile(means, 97.5)), 4)]


def score(items: list[dict], res: dict[int, dict]) -> dict:
    per = []
    for x in items:
        r = res.get(x["idx"], {})
        p = r.get("pred")
        ok = isinstance(p, dict)
        e = {k: (abs(p[k] - x[k]) if ok else np.nan) for k in KEYS}
        per.append({"idx": x["idx"], "answered": ok, "acc75": bool(ok and e["carb"] <= 7.5),
                    **{f"ae_{k}": e[k] for k in KEYS}, "secs": r.get("secs", 0), "cost": r.get("cost", 0), "calls": r.get("calls", 0)})
    return per


def summarize(items: list[dict], per: list[dict]) -> dict:
    a = [p for p in per if p["answered"]]
    tru = {x["idx"]: x for x in items}
    out = {"n": len(per), "answer_rate": round(len(a) / len(per), 4),
           "carb_acc75": round(float(np.mean([p["acc75"] for p in per])), 4)}
    for k in KEYS:
        out[f"{k}_mae"] = round(float(np.nanmean([p[f"ae_{k}"] for p in a])), 2) if a else None
        tot = sum(tru[p["idx"]][k] for p in a)
        out[f"{k}_wmape"] = round(100 * float(np.nansum([p[f"ae_{k}"] for p in a])) / tot, 2) if a and tot else None
    out["secs_avg"] = round(float(np.mean([p["secs"] for p in per])), 2)
    out["cost_avg"] = round(float(np.mean([p["cost"] for p in per])), 6)
    out["calls_avg"] = round(float(np.mean([p["calls"] for p in per])), 2)
    return out


def dev_ids(rows: list[dict], n: int = 300) -> set:
    """调试集：和 A/B 抽样都不重叠的 300 条（seed 7）。改方法只看它；全量结果报告时把它排除。"""
    rows = sorted(rows, key=lambda r: r["idx"])
    _, set_a, set_b = sample(rows, 500, 300)
    pool = [r for r in rows if r["idx"] not in set_a | set_b]
    return {r["idx"] for r in random.Random(7).sample(pool, n)}


def build_sets(rows: list[dict], which: str, n: int, n_who: int):
    """返回 (要跑的题, {子集名: 判定函数}, 做配对比较的子集)"""
    if which == "sample":
        items, set_a, set_b = sample(rows, n, n_who)
        subsets = {"A_paper_sample": lambda x: x["idx"] in set_a,
                   "A_metric": lambda x: x["idx"] in set_a and x["serving_type"] == "metric",
                   "A_natural": lambda x: x["idx"] in set_a and x["serving_type"] == "natural",
                   "B_non_us_who": lambda x: x["idx"] in set_b,
                   "B_metric": lambda x: x["idx"] in set_b and x["serving_type"] == "metric",
                   "B_natural": lambda x: x["idx"] in set_b and x["serving_type"] == "natural"}
        return items, subsets, ["A_paper_sample", "B_non_us_who"]
    dev = dev_ids(rows)
    if which == "dev":
        items = [r for r in rows if r["idx"] in dev]
        subsets = {"dev": lambda x: True, "dev_us": lambda x: x["source"] == "wweia", "dev_non_us": lambda x: x["source"] == "who"}
        return items, subsets, ["dev"]
    items = rows   # full：论文的 11,857 条全部跑；主结果排除调试集
    subsets = {"full_all": lambda x: True,
               "full_test": lambda x: x["idx"] not in dev,
               "test_us": lambda x: x["idx"] not in dev and x["source"] == "wweia",
               "test_non_us": lambda x: x["idx"] not in dev and x["source"] == "who",
               "test_metric": lambda x: x["idx"] not in dev and x["serving_type"] == "metric",
               "test_natural": lambda x: x["idx"] not in dev and x["serving_type"] == "natural"}
    return items, subsets, ["full_test", "test_us", "test_non_us"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", choices=["sample", "dev", "full"], default="sample")
    ap.add_argument("--n", type=int, default=500)
    ap.add_argument("--n_who", type=int, default=300)
    ap.add_argument("--variants", nargs="+", default=["base", "cot", "app", "tool"])
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()
    rows = load()
    items, subsets, paired_on = build_sets(rows, a.set, a.n, a.n_who)
    print(f"NutriBench {CONFIG} · {a.set}：{len(items)} 条")
    want = list(a.variants)
    run_list = [v for v in want if v != "hybrid"]
    if "hybrid" in want:
        run_list += [v for v in ("cot", "tool2") if v not in run_list]
    res = {v: run_variant(v, items, a.workers) for v in run_list}
    if "hybrid" in want:
        res["hybrid"] = {i: {"idx": i, **hybrid(res["tool2"].get(i, {}), res["cot"].get(i, {})),
                             "secs": res["tool2"].get(i, {}).get("secs", 0) + res["cot"].get(i, {}).get("secs", 0),
                             "calls": res["tool2"].get(i, {}).get("calls", 0) + res["cot"].get(i, {}).get("calls", 0),
                             "cost": res["tool2"].get(i, {}).get("cost", 0) + res["cot"].get(i, {}).get("cost", 0)}
                         for i in (x["idx"] for x in items)}
    show = [v for v in ["base", "cot", "app", "tool", "tool2", "hybrid"] if v in res]
    pers = {v: score(items, res[v]) for v in show}
    report = {"benchmark": f"NutriBench {CONFIG} (HF {DATASET})", "set": a.set, "n": len(items), "seed": SEED, "model": config.DEEPSEEK_MODEL,
              "labels": {v: LABEL[v] for v in show},
              "reference": "论文 v1 全量上报告的最好成绩：GPT-4o + CoT，碳水 Acc@7.5 = 66.82%（arXiv:2407.12843）", "results": {}}
    if "hybrid" in res:
        routes = [res["hybrid"][x["idx"]].get("route") for x in items]
        report["hybrid_routes"] = {r: routes.count(r) for r in set(routes)}
    for sname, f in subsets.items():
        ids = {x["idx"] for x in items if f(x)}
        sub = [x for x in items if x["idx"] in ids]
        report["results"][sname] = {v: summarize(sub, [p for p in pers[v] if p["idx"] in ids]) for v in show}
    for ref in ("base", "cot", "tool"):
        if ref not in pers:
            continue
        report[f"paired_vs_{ref}"] = {}
        b = {p["idx"]: p for p in pers[ref]}
        for sname in paired_on:
            ids = {x["idx"] for x in items if subsets[sname](x)}
            report[f"paired_vs_{ref}"][sname] = {}
            for v in show:
                if v in ("base", ref) or (ref == "tool" and v not in ("tool2", "hybrid")):
                    continue
                pairs = [(p, b[p["idx"]]) for p in pers[v] if p["idx"] in ids]
                acc = np.array([float(p["acc75"]) - float(q["acc75"]) for p, q in pairs])
                both = [(p, q) for p, q in pairs if p["answered"] and q["answered"]]
                ae = np.array([p["ae_carb"] - q["ae_carb"] for p, q in both])
                ke = np.array([p["ae_energy"] - q["ae_energy"] for p, q in both])
                report[f"paired_vs_{ref}"][sname][v] = {"carb_acc75_diff": round(float(acc.mean()), 4), "carb_acc75_ci95": _boot(acc),
                                                        "carb_mae_diff": round(float(ae.mean()), 2), "carb_mae_ci95": _boot(ae),
                                                        "energy_mae_diff": round(float(ke.mean()), 1), "energy_mae_ci95": _boot(ke)}
    tag = f"{a.n}_{a.n_who}" if a.set == "sample" else a.set
    out = RESULTS_DIR / f"nutribench_{CONFIG}_{tag}.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1))
    print(f"\n写入 {out}")
    for sname in subsets:
        print(f'\n== {sname} ==\n{"方法":<30}{"碳水 Acc@7.5":>12}{"碳水 MAE":>10}{"热量 MAE":>10}{"热量 wMAPE":>11}{"$/条":>10}')
        for v in show:
            s_ = report["results"][sname][v]
            print(f'{LABEL[v]:<26}{s_["carb_acc75"] * 100:>11.1f}%{s_["carb_mae"]:>10}{s_["energy_mae"]:>10}{s_["energy_wmape"]:>10}%{s_["cost_avg"]:>10}')
        for ref in ("base", "cot", "tool"):
            for v, d in report.get(f"paired_vs_{ref}", {}).get(sname, {}).items():
                print(f'  {v} vs {ref}：Acc@7.5 {d["carb_acc75_diff"] * 100:+.1f} 点 (95% CI {d["carb_acc75_ci95"][0] * 100:+.1f} ~ {d["carb_acc75_ci95"][1] * 100:+.1f})，'
                      f'碳水 MAE {d["carb_mae_diff"]:+.1f} g (CI {d["carb_mae_ci95"][0]:+.1f} ~ {d["carb_mae_ci95"][1]:+.1f})')
    if "hybrid_routes" in report:
        print("hybrid 路由：", report["hybrid_routes"])

if __name__ == "__main__":
    main()
