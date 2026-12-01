#!/bin/bash
# 双击运行 NutriBench：调试集 300 条（不参与最终成绩）：比较 v1 / v2 / 路由
cd "$(dirname "$0")"
mkdir -p results
{
  echo "== $(date) =="
  .venv/bin/python -c "import pyarrow" 2>/dev/null || .venv/bin/pip install -q pyarrow
  .venv/bin/python -u -m evals.nutribench --set dev --variants base cot tool tool2 hybrid --workers 12
  echo "== done $(date) =="
} 2>&1 | tee results/log_nutribench_dev.txt
