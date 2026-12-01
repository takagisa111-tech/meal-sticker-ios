#!/bin/bash
# 双击运行：公开基准 NutriBench（文字餐食描述 → 营养），同一模型比较 4 种方法，论文同分布 500 条 + 非美国来源 300 条，配对 bootstrap
cd "$(dirname "$0")"
mkdir -p results
{
  echo "== $(date) =="
  .venv/bin/python -c "import pyarrow" 2>/dev/null || .venv/bin/pip install -q pyarrow
  .venv/bin/python -u -m evals.nutribench --set sample --n 500 --n_who 300 --variants base cot app tool --workers 8
  echo "== done $(date) =="
} 2>&1 | tee results/log_nutribench.txt
