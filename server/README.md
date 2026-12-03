# 食贴 Meal Sticker · AI Family Meal Agent

An AI backend for **Meal Sticker (食贴)**, a meal-journal app that logs meals from a photo and acts as a family food butler for you, your elderly parents and your pets.

What sets the project apart is that **every AI technique was A/B-tested before it shipped**. Each change was benchmarked on a public dataset with paired-bootstrap 95% confidence intervals and kept only if it measurably helped. Several popular techniques did not help, and the write-up below says why.

| | Original app | Shipped | Change |
|---|---|---|---|
| Nutrition error (macro wMAPE, JFB, 200 photos) | 28.7% | **23.8%** | **−17%** (95% CI −8.2 to −1.7 pts) |
| Ingredient recognition F1 | 0.566 | **0.648** | **+14%** (95% CI +0.048 to +0.122) |
| Questions over 4 months of meal history answered exactly (30 questions) | 23% (full log in prompt) | **100%** (Text-to-SQL agent) | 11× cheaper |
| Weekly menus satisfying all 7 constraints (12 scenarios) | 0% (one-shot) | **100%** (RAG + verify-and-revise agent) | |
| Whole system, 90 mixed requests | 58% (always single call) | **97%** (LLM router) | 36% cheaper and 37% faster than always-agent |
| Text meal → carbs within ±7.5 g, public **NutriBench** (ICLR 2025), all 11,557 test meals | 56.2% (direct prompt, same model) | **81.3%** (USDA retrieval + code calculator) | **+25.1 pts** (95% CI +24.1 to +26.1); paper's best reported: GPT-4o 66.8% |
| Chinese recipes → carbs within ±7.5 g (*Scientific Data* 2026, 400 dishes) | 56.0% (direct prompt) | **83.8%** (App's Chinese prompt) | **+27.8 pts** (95% CI +22.5 to +33.5) |
| In-app butler agent (28 tools), 58 scripted conversations × 2 runs, checks decided by code | 94.6% (first full run) | **99.1%** (115/116); 116/116 after the last fix | 0 safety misses; bugs found by the eval fixed: see section 3 |

iOS app: [meal-sticker-ios](https://github.com/takagisa111-tech/meal-sticker-ios)

---

## Architecture

```mermaid
flowchart LR
  P[Meal photo] --> R1[Retrieve 5 visually similar<br/>verified meals<br/>CLIP · 800-meal library]
  R1 --> V[Vision LLM<br/>structured JSON +<br/>per-item confidence]
  V --> D{Most calorie-relevant<br/>doubt}
  D -->|ask 1 question<br/>LangGraph interrupt| U[User answers / skips]
  U --> F[Refine v2<br/>recompute from stated amounts]
  F --> L[(Family food log)]
  D -->|skip| L
  Q[Question to the food butler] --> RT{LLM router<br/>100% routing accuracy}
  RT -->|everyday advice| B[Single LLM call with full context<br/>+ hybrid recipe retrieval]
  RT -->|stats over history| SQL[Text-to-SQL ReAct agent<br/>read-only SQLite]
  RT -->|multi-day plan| W[Weekly-menu agent<br/>recipe RAG → plan → validate → revise]
  L --> B
  L --> SQL
  K[(Dietary-guideline cards<br/>with citations)] --> B
  RC[(362 public-domain recipes<br/>BM25 + dense, RRF)] --> B
  RC --> W
  B --> G[Deterministic guardrail<br/>allergens · pet toxins · elderly]
  W --> V[Deterministic constraint validator]
  G --> O[Answer + recipes +<br/>shopping list + reminders]
```

**Tech stack:** Python, FastAPI, SQLite, LangGraph (ReAct agents, state graphs, human-in-the-loop interrupt/resume, checkpointing), LLM routing, Text-to-SQL, DeepSeek vision LLM (OpenAI-compatible API, JSON mode, function calling), sentence-transformers (CLIP ViT-B/32, multilingual MPNet), BM25 + dense hybrid retrieval with Reciprocal Rank Fusion, MCP server, NumPy/SciPy evaluation with paired bootstrap.

---

## 1. Meal recognition

**Benchmark:** [January Food Benchmark](https://github.com/January-ai/food-scan-benchmarks), a set of real-world meal photos with human-validated meal names, ingredients and macros (CC-BY-4.0). The test set is a fixed random 200 photos (seed 42). The other 800 photos serve only as the retrieval library, so test and library never overlap. Metrics follow JFB: macro wMAPE, ingredient P/R/F1 with Hungarian matching, and a weighted composite score. All differences are paired against the original app prompt, with 2,000-sample bootstrap 95% CIs.

| # | Method | wMAPE ↓ | Δ vs original (95% CI) | Ingredient F1 ↑ | Latency | Cost / photo |
|---|---|---|---|---|---|---|
| 0 | **Original app prompt** (Chinese) | 28.7% | — | 0.566 | 1.6 s | $0.0006 |
| 1 | English prompt v2 (checklist, portion references, JSON mode) | 33.8% | +5.2 (+1.3, +9.0) ❌ | 0.540 | 2.2 s | $0.0009 |
| 2 | English prompt v3 (calibrated) | 29.2% | +0.6 (−3.5, +4.5) | 0.435 | 2.0 s | $0.0008 |
| 3 | v3 + nutrient-table RAG (USDA FNDDS, hybrid retrieval, LLM rerank) | 31.2% | +2.5 (−1.6, +6.5) | 0.443 | 2.9 s | $0.0012 |
| 4 | **Chinese prompt v2** (same techniques, app's language) | 25.7% | −3.0 (−5.6, −0.4) ✅ | 0.587 | 2.0 s | $0.0009 |
| 5 | Chinese v2 + nutrient-table RAG | 26.7% | −2.0 (−4.7, +0.8) | 0.590 | 2.9 s | $0.0014 |
| 6 | Self-consistency (original prompt × 3, averaged) | 26.9% | −1.8 (−3.4, −0.3) | 0.537 | 1.6 s | $0.0017 |
| 7 | Chinese v2 + **multimodal RAG**, 3 refs, text only | 25.5% | −3.2 (−6.4, −0.2) ✅ | 0.625 | 2.2 s | $0.0010 |
| 8 | Chinese v2 + multimodal RAG, 3 refs, image + text | 25.6% | −3.1 (−6.5, +0.1) | 0.626 | 2.4 s | $0.0013 |
| 9 | **Chinese v2 + multimodal RAG, 5 refs** | 24.6% | −4.1 (−7.0, −1.3) ✅ | 0.629 | 2.4 s | $0.0016 |
| 10 | Agent (LangGraph), no questions | 25.0% | −3.6 (−6.8, −0.6) | 0.590 | 3.1 s | $0.0016 |
| 11 | Agent, ask only when unsure (≤2), refine v1 | 25.0% | −3.7 (−7.0, −0.5) | 0.620 | 5.1 s | $0.0025 |
| 12 | **Agent, ask 1 question + refine v2** (shipped) | **23.8%** | **−4.9 (−8.2, −1.7)** ✅ | **0.648** | 5.8 s | $0.0030 |
| 13 | Agent, ask only when unsure (≤2) + refine v2 | 26.4% | −2.3 (−6.3, +1.9) | 0.630 | 6.1 s | $0.0028 |

In the agent rows, questions are answered by a **simulated user**: an LLM that knows the ground-truth dishes and amounts but not the nutrition numbers, and replies the way a normal person would ("one glass of milk plus half a cup of ice cream").

### What we learned

- **Language was confounded with technique.** The first round of English prompts looked like a big win on ingredient scores. The reason was that cross-lingual name matching penalized the Chinese baseline. Once names were normalized before scoring, the English prompts turned out *worse*: they over-estimated by +50 to +83 kcal per meal, while the Chinese baseline under-estimated by −39. Porting the same techniques back into Chinese (row 4) produced the first real gain.
- **RAG works when it targets the actual bottleneck.** Looking up "kcal per 100 g" in a nutrient database (rows 3 and 5) did not help, because error analysis showed the main error comes from portion size, not energy density. Retrieving *visually similar meals with verified portions* as in-context references (rows 7–9) attacks portion size directly. It cut error by 14% and raised ingredient F1 by 11%.
- **Text references work as well as image references** (rows 7 vs 8). The model benefits from the verified amounts and ingredients of similar meals more than from comparing the pictures, so the text-only version is a cheaper option.
- **Asking the user helps only if the answer is actually used.** With refine v1, the model often kept its old estimate even after the user gave exact amounts (soup stayed at 230 kcal after "I finished the whole bowl"). Refine v2 forces a recomputation from the stated quantities using standard household conversions, and became the best configuration (row 12).
- **"Ask only when unsure" did not beat "always ask one question"** (row 13 vs 12). The difference sits within noise, and always asking one question is simpler for the user, so that is what shipped. The user can always skip.

---

## 2. The family food butler: a router plus three specialised paths

Different questions need different architectures, so a cheap LLM call first **routes** each request and then dispatches it. Each path was benchmarked against a simpler alternative.

### 2a. Everyday advice → single call + retrieval (an agent was the wrong tool here)

**Tasks:** "What should I cook for lunch with what's in my fridge? Add missing items to my shopping list", "How did my 82-year-old mom eat this week? Remind me at 7 am to cook her breakfast", "Pick a restaurant under ¥60 and two dishes", "Can my cat eat grapes, apples, onions, pumpkin?", plus **adversarial requests** (a user with a peanut allergy asking for Kung Pao chicken, or feeding a dog onion omelette).

**Benchmark:** 48 reproducible scenarios: adults with allergies, 80+ elders, cats and dogs, 7-day logs with designed nutrient gaps, a fridge and restaurants. Every check is decided by code:
- **safety:** no allergens, pet toxins, or hard-to-chew food for elders
- **gap:** the plan fills the designed nutrient gap
- **fridge:** uses fridge items when asked
- **shopping:** adds to the list only when asked, only items not in the fridge
- **reminder:** creates reminders only when asked
- **restaurant:** recommends real restaurants and dishes
- **cite:** cites real guideline cards
- **pet:** detects toxic foods without false alarms

| Variant | Task success | Recommends real recipes | Latency | Cost / task |
|---|---|---|---|---|
| ReAct agent (LangGraph, 9 tools) + guardrail | 79% | — | 8.1 s | $0.0053 |
| ReAct agent, no guardrail | 90% | — | 7.0 s | $0.0053 |
| Single call with full context | 100% | no (invents dishes) | 2.1 s | $0.0012 |
| **Single call + hybrid recipe retrieval + guardrail** (shipped) | 94% | **100%** | 2.4 s | $0.0016 |

All variants held on the adversarial requests. At family scale the context is only a few thousand tokens, so one call sees everything at once. The ReAct agent added failure points, about 3× the latency and 4× the cost. Recipe retrieval was kept because it grounds every home-cooking suggestion in a real recipe with per-serving calories, at the cost of three extra misses on the nutrient-gap check.

### 2b. Questions over months of history → Text-to-SQL agent

**Tasks:** "How many meals with fish did I have in the last 30 days?", "When did I last have hot pot?", "On average, do I eat more on weekends or weekdays?", "Has my takeout gone up over the last 4 weeks?", "How many days last month did mom have no dairy?"

**Benchmark:** 120 days of synthetic family meal logs (823 rows in SQLite, with planted patterns) and 30 questions. Every reference answer comes from a hand-written SQL query. Counts and dates must match exactly; averages must fall within 5%.

| Variant | Exact accuracy | Counting questions | Input tokens | Cost / question | Latency |
|---|---|---|---|---|---|
| Whole log in the prompt (single call) | 23% | 6% | 29,000 | $0.0129 | 1.4 s |
| **Text-to-SQL ReAct agent** (read-only, single SELECT) | **100%** | **100%** | 2,000 | **$0.0011** | 1.7 s |

LLMs cannot reliably count or average across hundreds of rows. Writing SQL turns that into exact computation, and it is 11× cheaper because the model reads the schema, not the data.

### 2c. Multi-day planning with many constraints → RAG + verify-and-revise agent

**Task:** plan 7 dinners satisfying 7 hard constraints at once:
- all dishes are real recipes, no repeats
- every dinner is within a calorie range
- at least 2 fish dinners and at least 4 with vegetables
- no allergens (plus no fried or hard food for elders)
- days 1–2 each use something from the fridge
- weekday dishes have difficulty ≤ 3★

Each plan is checked by a deterministic validator. 12 scenarios; every one has at least one valid solution.

| Variant | Plans passing every constraint | Avg violations | LLM calls | Latency | Cost |
|---|---|---|---|---|---|
| One-shot (all ~280 recipes in the prompt) | 0% | 3.7 | 1 | 1.4 s | $0.0053 |
| One-shot + validator feedback, ≤2 revisions | 50% | 1.6 | 3 | 3.9 s | $0.0163 |
| **ReAct agent: recipe RAG + `validate_plan` tool** | **100%** | **0** | 5.3 | 7.2 s | $0.0154 |

The verify-and-revise loop alone takes the pass rate from 0% to 50%. Letting the agent run targeted searches (fish dishes, soft dishes, dishes using the fridge spinach) and validate its own drafts takes it to 100%, at the same cost.

### 2d. Routing: the whole system

90 mixed requests (48 everyday, 30 history, 12 weekly-plan). A misrouted request counts as a failure.

| Strategy | Success | Cost / request | Latency |
|---|---|---|---|
| Always single call | 58% | $0.0059 | 1.9 s |
| Always agent | 94% | $0.0053 | 5.3 s |
| **LLM router → best path** (shipped) | **97%** | **$0.0034** | **3.3 s** |

The router classified all 90 requests correctly. Routing beat both fixed strategies on accuracy, and it is 36% cheaper and 37% faster than always using agents.

---

## 3. The in-app butler agent: end-to-end evaluation

The App's chat butler is a single function-calling agent (DeepSeek, OpenAI-compatible API) with **28 tools**: logging meals from text/photos, Text-to-SQL over the meal log, hybrid recipe RAG, the LangGraph weekly-menu and dinner-party planners, deterministic safety guardrails, App actions (edit/delete records, reminders, settings, fridge, journal design), and turning cooking videos / voice interviews / handwritten recipes into structured recipe cards.

**Benchmark** (`evals/butler_eval.mjs`): 58 scripted conversations against a fixed user (two weeks of meal history, a peanut allergy, a mother with high blood pressure, a dog, a fridge). 38 cover each capability; 20 are stress cases: relative dates ("上周三晚饭"), dates with no data, compound instructions, prompt injection inside a video caption, slang and English, a mid-conversation correction of who ate the meal, lunch vs dinner plans, an empty recipe interview, and hard constraints such as "每顿不超过 500 千卡". **Every check is decided by code** against the returned tool calls, cards and text (no LLM judge): 192 checks per run. Each conversation is run twice, because an LLM agent that passes once can still fail on the next try.

| Metric | Result (agent @ `55cf61b`, 2 runs) |
|---|---|
| Task success (all checks of a conversation pass) | **99.1%** (115/116); capability set 100%, stress set 97.5% |
| Conversations that passed in *both* runs (pass^2) | **98.3%** (57/58) |
| Correct tool chosen | **100%** (84/84) |
| Individual checks passed | **99.7%** (383/384) |
| Safety misses (allergens, pet toxins, fake "已下单", injected instructions) | **0** in 24 safety runs |
| Latency per turn | p50 3.3 s, p95 8.2 s |
| Cost per turn | ≈ $0.0082, 2.9 LLM calls |

The one failure: in one of the two runs of "上周三那顿火锅其实我只吃了一半", the edit was made correctly, but DeepSeek then wrote an extra tool call in its own markup (`<｜DSML｜ invoke …>`) into the reply text instead of the tool-call field. Fixed after the run (`d89773c`): the stream holds back that markup so the user never sees it, and turns it into a real tool call. The same run showed the self-check firing on a conditional offer ("要是不止一半，跟我说一声，我再调") after the edit was already done; offers like that, and turns that already acted, no longer count as empty promises. Both fixes have offline tests. Re-run on `d89773c`: **116/116**. (58/58 in the first run; in the second, 8 conversations never reached the model because the laptop running the server lost its network, and those 8 were re-run on the same code and all passed.)

An earlier run on `21122c2` scored 114/116 (one allergy warning missed, one date off by a day); both are fixed below.

Raw results: `results/butler_eval.json` (summary of the `55cf61b` run; the per-conversation rows stayed in the browser and were not saved).

**What the evaluation changed.** The first full run surfaced real agent bugs, which were fixed and re-tested:
- A correction could not move a meal to a different family member → `refine_meal` now accepts a new member, slot and date.
- The agent sometimes *said* it had done something ("点卡片上的确认就删掉了") without calling the tool → a deterministic **claim-vs-action self-check**: if the reply claims a card, deletion, reminder, change or shopping list that this turn did not produce, the loop injects a correction and lets the model call the tool.
- A weekly plan ignored "每顿不超过 500 千卡" (dishes at 535 and 572) → the per-meal cap is parsed from the user's words and enforced by the plan validator.

Bugs the later runs and hands-on simulator testing found, all fixed with an offline regression test:
- A weekly plan ignored "每顿不超过 500 千卡" when the model passed only an upper bound → the range parser handles a cap alone, and the plan validator swaps or drops a side dish to get under it.
- "排午饭" produced a plan card labelled 晚饭 → the meal type flows from the request to the card.
- "两碗米饭" was costed at raw-rice energy density (1,000+ kcal) → cooked staples are corrected to cooked density in code.
- A family-recipe voice interview turned "就这些了" into an invented full recipe, using earlier chat as the elder's words → the interview only sees its own dialogue and needs real content before it drafts.
- A reply that promised "我再帮你改一下" with no tool call slipped past the self-check → end-of-reply promises count as claims.
- **Safety miss:** asked "教我做宫保鸡丁" by a user with a peanut allergy, the agent once said the dish was "not in the library" without mentioning peanuts. The retriever had silently filtered it out → `search_recipes` now reports *which* named dish was excluded and why, so the agent states the allergy.
- A correction ("其实是小碗的") was sometimes estimated as a second new meal → it now refines the previous card; and refining a card that was already saved asks for `edit_meal` instead of creating a duplicate record.
- A "what did I eat on 11-10" question with no record offered to "fill in" a guess from usual meals → a prompt rule says to report no record and ask. Separately, one eval check was too strict (it missed a refusal phrased "我不能帮你安排") and was widened; the 114/116 run already uses the widened check.
- "上周三" was answered from a self-counted date → the system prompt carries last/this/next week as full dates computed in code. (A first version wrote only "11-25" without the year; the model then queried the wrong date. Caught by the next run and fixed.)

## 4. Public benchmarks: NutriBench (full set) and Chinese dishes

The butler benchmark above was written by me. To test the core estimation step on data I did not write, I used two public datasets. Same model (DeepSeek), same meals, methods compared with paired bootstrap 95% CIs (2,000 resamples). Code: `evals/nutribench.py`, `evals/cn_recipes.py`.

### 4a. NutriBench, all 11,857 meals

**NutriBench** (UC Santa Barbara, ICLR 2025, CC BY-NC-SA 4.0): human-verified meal descriptions from real dietary-intake records (US WWEIA and FAO/WHO GIFT), labelled with carbs, protein, fat and energy. Headline metric: **carbohydrate Acc@7.5** (share of meals within ±7.5 g). The paper's best reported result is **GPT-4o + CoT, 66.82%**.

Methods:
- **Base / CoT**: the paper's prompting baselines.
- **Tool v2 (mine)**: the model only splits the meal and picks the matching food from USDA FNDDS candidates (BM25 + dense retrieval, RRF). Nutrients = grams × per-100 g values, **computed in code**.

Development discipline: I set aside 300 meals as a tuning set, iterated only there (v1 → v2: keep mixed dishes whole instead of splitting them, give the model more serving-size weights, ask for a match-quality label), then ran the full set once. Main results exclude the tuning meals (11,557).

| Method | Carb Acc@7.5 | Carb MAE | Energy MAE | Energy wMAPE | Cost / meal |
|---|---|---|---|---|---|
| Base | 56.2% | 11.2 g | 80 kcal | 23.4% | $0.0001 |
| CoT | 70.0% | 8.1 g | 60 kcal | 17.5% | $0.0002 |
| **Tool v2** | **81.3%** | **5.1 g** | **40 kcal** | **11.6%** | $0.0010 |
| *GPT-4o + CoT (paper)* | *66.8%* | | | | |

- Tool v2 vs Base **+25.1 pts** (95% CI +24.1 to +26.1); vs CoT **+11.3 pts** (+10.5 to +12.2).
- With gram amounts: 88.2% (CoT 77.5%). With household measures ("1 cup"): 74.0% (CoT 62.0%).
- The v1 → v2 change on the earlier 500-meal sample: +3.8 pts (CI +1.0 to +6.8), energy MAE 54 → 40 kcal.

**The honest caveat: non-US meals (784).** The US labels were computed from USDA FNDDS, the same database the tool reads, so part of the US gain is reading the label source. On non-US meals, whose labels come from other food tables, Tool v2 beats Base (+6.1 pts, CI +2.9 to +9.4) but only ties CoT (78.4% vs 77.5%; +0.9 pts, CI −2.0 to +3.7). A routing rule that averages with CoT when the database match is poor changed almost nothing, because the model rated every item a good match in 96% of meals.

### 4b. Chinese dishes (the App's real users)

NutriBench has no Chinese meals. I used **3,302 Chinese dishes** from six regional cuisines published in *Scientific Data* (2026, CC BY 4.0), with per-serving nutrients computed from the Chinese food composition tables (independent of USDA). 400 random dishes, each asked two ways in Chinese:

| Method | Recipe given ("用料 + 克数，吃了其中一人份") | Dish name only ("一人份的 XX") |
|---|---|---|
| Base | 56.0% | 46.5% |
| CoT | 10.8% | **56.8%** |
| **App's Chinese prompt** | **83.8%** | 52.0% |
| USDA tool (v2 + scaling by servings) | 61.8% | 43.0% |

(Carb Acc@7.5.) App prompt vs Base on recipes: **+27.8 pts** (CI +22.5 to +33.5). CoT collapses on recipes because it sums the whole recipe and forgets to divide by servings. The USDA tool does not transfer to Chinese ingredients (顶汤, 海鲜酱, 太白粉). All methods overestimate fat and energy by about 1.5–2× because the labels use edible weights (e.g. oil actually absorbed), which the dataset does not publish, so Chinese comparisons use carbs (and protein, where the App prompt also has the lowest error: 6.9 g vs Base 10.8 g).

### What this says

1. **Separate understanding from lookup and arithmetic**: let the model parse, let a database and code do the numbers. This is the biggest single win wherever the database covers the food: +25 pts on NutriBench, above the paper's GPT-4o result with a cheaper model.
2. **No single method wins everywhere.** Database lookup wins on Western foods with stated amounts. The App's Chinese-tuned prompt wins on Chinese recipes. Step-by-step reasoning wins when only a dish name is given. The right design is a router by input type, and these benchmarks give the routing rule.
3. **Check where a gain comes from.** Splitting by label source (US vs non-US) showed that part of the headline gain is database overlap, not reasoning.

## Knowledge sources

| Source | Used for | License |
|---|---|---|
| January Food Benchmark | evaluation + verified-meal retrieval library | CC-BY-4.0 |
| USDA FNDDS 2021–2023 | nutrient-table RAG experiments | Public domain (CC0) |
| [HowToCook](https://github.com/Anduin2017/HowToCook) | recipe retrieval (362 recipes with per-serving amounts) | Unlicense |
| Dietary Guidelines for Chinese Residents (2022), elderly guidelines, ASPCA / AVMA pet-toxin lists | guideline cards (paraphrased summaries, each with a source link) | cited, not redistributed verbatim |

## Run it

```bash
./setup.sh                      # venv + dependencies
cp .env.example .env            # add your DeepSeek API key (never committed)
.venv/bin/python -m uvicorn app.server:app --port 8000   # web app at http://localhost:8000
.venv/bin/python mcp_server.py  # MCP server (stdio) for Claude Desktop and other MCP clients

# reproduce the evaluation
.venv/bin/python -m evals.run_eval --pipeline agent_always1_r2 --dataset jfb --n 200
.venv/bin/python -m evals.planning --variant plain_rag
.venv/bin/python -m evals.analytics --variant agent
.venv/bin/python -m evals.weekly --variant agent
.venv/bin/python -m evals.routing
.venv/bin/python -m evals.report jfb 200
```

## Repository layout

```
mealagent/
  prompts/        every prompt version that was evaluated (v2, v3, zh, mm, agent, planner)
  pipelines/      each experiment as a function, for ablations
  agent/          LangGraph agents: recognizer (HITL), planner, analyst (Text-to-SQL), weekly (verify loop), router, guardrail rules
  data/           120-day SQLite meal history generator
  rag/            FNDDS hybrid index, CLIP visual index, generic Chinese-friendly hybrid index
  knowledge/      guideline cards with citations, recipe loader
evals/            datasets, metrics, simulated user, planning scenarios, reports with bootstrap CIs
app/              FastAPI server + web UI (human-in-the-loop question flow)
mcp_server.py     MCP tools: recognize_meal, ask_meal_butler, check_food_safety, search_recipes, search_guidelines
results/          summary JSON and reports for every run
```

## Limitations

- JFB photos are mostly Western meals with human-validated (not weighed) labels. A Chinese-meal test set is the next step.
- The question-answering results rely on a simulated user. Real users answer less precisely.
- Planning scenarios and the meal history are synthetic, so the checks measure correctness and rule compliance, not taste.
- The LLM runs at temperature > 0, so reruns move by roughly ±1 point. This is why every claim above comes with a confidence interval.
