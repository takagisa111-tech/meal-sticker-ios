"""中国菜测试集：Scientific Data 2026「3,302 道中国菜的营养、环境与经济评估」（六大菜系，CC BY 4.0）
https://doi.org/10.6084/m9.figshare.29977027   数据下载：双击 fetch_cn.command

标注：作者按每道菜的食材克数，用中国营养学会《食物成分数据库》逐项算出的每人份营养。
和 USDA 数据库无关，所以检索 USDA 的方法在这里拿不到"标注来源"的便宜，是对中文场景的独立检验。

两种问法（都用中文，像 App 用户那样说）：
  recipe：给出菜名、几人份和每样食材的克数，"我吃了其中一人份"（对应 NutriBench 的 metric）
  name：只说"我吃了一人份的 XX 菜"（最接近用户日常的说法，份量要模型自己判断，难度大）
真值都是这道菜的每人份碳水 / 蛋白质 / 脂肪 / 热量。

运行：python -m evals.cn_recipes --n 400 --variants base cot app tool3 hybrid3
"""
from __future__ import annotations

import argparse
import json
import random

import numpy as np

from mealagent import config
from mealagent.config import DATA_DIR, RESULTS_DIR
from evals import nutribench as nb

DIR = DATA_DIR / "cn_recipes"
CACHE = DIR / "dishes.jsonl"
SEED = 42


def load() -> list[dict]:
    if not CACHE.exists():
        import pandas as pd
        ing = pd.read_excel(DIR / "Price-content.xlsx", sheet_name="Sheet1")
        per = pd.read_excel(DIR / "Nutritional_content-unit.xlsx", sheet_name="Results per serving")
        rows = []
        for (cuisine, name), g in ing.groupby(["菜系", "菜名"], sort=True):
            m = per[(per["菜系"] == cuisine) & (per["菜名"] == name)]
            if m.empty:
                continue
            r = m.iloc[0]
            foods = [(str(a).strip(), float(b)) for a, b in zip(g["处理后食材名称"], g["processed_gram"]) if str(a).strip() and float(b) > 0]
            if not foods or float(r["Energy_per_serving"]) <= 0:
                continue
            rows.append({"cuisine": cuisine, "name": str(name).strip(), "serving": int(r["Serving"]), "foods": foods,
                         "carb": float(r["CHO_per_serving"]), "protein": float(r["Protein_per_serving"]),
                         "fat": float(r["Fat_per_serving"]), "energy": float(r["Energy_per_serving"])})
        with open(CACHE, "w") as f:
            for x in rows:
                f.write(json.dumps(x, ensure_ascii=False) + "\n")
    return [json.loads(l) for l in CACHE.read_text().splitlines()]


def items_for(dishes: list[dict]) -> list[dict]:
    out = []
    for d in dishes:
        base = {k: d[k] for k in nb.KEYS}
        foods = "、".join(f"{n}{g:g}克" for n, g in d["foods"])
        out.append({"idx": f'recipe:{d["cuisine"]}:{d["name"]}', "fmt": "recipe", "cuisine": d["cuisine"], **base,
                    "meal_description": f'我做了一道{d["cuisine"]}「{d["name"]}」，一共 {d["serving"]} 人份，用料：{foods}。我吃了其中一人份。'})
        out.append({"idx": f'name:{d["cuisine"]}:{d["name"]}', "fmt": "name", "cuisine": d["cuisine"], **base,
                    "meal_description": f'我吃了一人份的{d["cuisine"]}「{d["name"]}」。'})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=400)
    ap.add_argument("--variants", nargs="+", default=["base", "cot", "app", "tool3", "hybrid3"])
    ap.add_argument("--workers", type=int, default=12)
    a = ap.parse_args()
    dishes = load()
    pick = random.Random(SEED).sample(sorted(dishes, key=lambda d: (d["cuisine"], d["name"])), min(a.n, len(dishes)))
    items = items_for(pick)
    print(f"中国菜：{len(dishes)} 道里随机 {len(pick)} 道 × 2 种问法 = {len(items)} 条")
    want = list(a.variants)
    run_list = [v for v in want if not v.startswith("hybrid")]
    hyb = {"hybrid": "tool2", "hybrid3": "tool3"}
    for h, t in hyb.items():
        if h in want:
            run_list += [v for v in ("cot", t) if v not in run_list]
    res = {v: nb.run_variant(v, items, a.workers, tag="cn") for v in run_list}
    for h, t in hyb.items():
        if h in want:
            res[h] = {x["idx"]: {"idx": x["idx"], **nb.hybrid(res[t].get(x["idx"], {}), res["cot"].get(x["idx"], {})),
                                 "cost": res[t].get(x["idx"], {}).get("cost", 0) + res["cot"].get(x["idx"], {}).get("cost", 0),
                                 "secs": 0, "calls": 0} for x in items}
    show = [v for v in ["base", "cot", "app", "tool", "tool2", "tool3", "hybrid", "hybrid3"] if v in res]
    pers = {v: nb.score(items, res[v]) for v in show}
    subsets = {"recipe": lambda x: x["fmt"] == "recipe", "name": lambda x: x["fmt"] == "name"}
    report = {"benchmark": "Chinese recipes (Scientific Data 2026, figshare 29977027, CC BY 4.0)", "dishes": len(pick), "seed": SEED,
              "model": config.DEEPSEEK_MODEL, "labels": {v: nb.LABEL[v] for v in show}, "results": {}, "paired": {}}
    for h in ("hybrid", "hybrid3"):
        if h not in res:
            continue
        routes = [res[h][x["idx"]].get("route") for x in items]
        report[f"{h}_routes"] = {r: routes.count(r) for r in set(routes)}
    for sname, f in subsets.items():
        ids = {x["idx"] for x in items if f(x)}
        sub = [x for x in items if x["idx"] in ids]
        report["results"][sname] = {v: nb.summarize(sub, [p for p in pers[v] if p["idx"] in ids]) for v in show}
        for ref in ("base", "cot"):
            if ref not in pers:
                continue
            b = {p["idx"]: p for p in pers[ref]}
            for v in show:
                if v in ("base", ref):
                    continue
                pairs = [(p, b[p["idx"]]) for p in pers[v] if p["idx"] in ids]
                acc = np.array([float(p["acc75"]) - float(q["acc75"]) for p, q in pairs])
                both = [(p, q) for p, q in pairs if p["answered"] and q["answered"]]
                ke = np.array([p["ae_energy"] - q["ae_energy"] for p, q in both])
                report["paired"].setdefault(sname, {})[f"{v}_vs_{ref}"] = {
                    "carb_acc75_diff": round(float(acc.mean()), 4), "carb_acc75_ci95": nb._boot(acc),
                    "energy_mae_diff": round(float(ke.mean()), 1), "energy_mae_ci95": nb._boot(ke)}
    out = RESULTS_DIR / f"cn_recipes_{len(pick)}.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1))
    print(f"\n写入 {out}")
    for sname in subsets:
        print(f'\n== {sname} ==\n{"方法":<30}{"碳水 Acc@7.5":>12}{"碳水 MAE":>10}{"热量 MAE":>10}{"热量 wMAPE":>11}{"$/条":>10}')
        for v in show:
            s_ = report["results"][sname][v]
            print(f'{nb.LABEL[v]:<26}{s_["carb_acc75"] * 100:>11.1f}%{s_["carb_mae"]:>10}{s_["energy_mae"]:>10}{s_["energy_wmape"]:>10}%{s_["cost_avg"]:>10}')
        for k, d in report["paired"].get(sname, {}).items():
            print(f'  {k}：Acc@7.5 {d["carb_acc75_diff"] * 100:+.1f} 点 (CI {d["carb_acc75_ci95"][0] * 100:+.1f} ~ {d["carb_acc75_ci95"][1] * 100:+.1f})，'
                  f'热量 MAE {d["energy_mae_diff"]:+.1f} (CI {d["energy_mae_ci95"][0]:+.1f} ~ {d["energy_mae_ci95"][1]:+.1f})')
    for h in ("hybrid", "hybrid3"):
        if f"{h}_routes" in report:
            print(f"{h} 路由：", report[f"{h}_routes"])


if __name__ == "__main__":
    main()
