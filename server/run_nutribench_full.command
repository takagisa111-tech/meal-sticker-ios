#!/bin/bash
# 双击运行 NutriBench：论文全量 11,857 条（主结果排除调试集）
cd "$(dirname "$0")"
mkdir -p results
{
  echo "== $(date) =="
  .venv/bin/python -c "import pyarrow" 2>/dev/null || .venv/bin/pip install -q pyarrow
  .venv/bin/python -u -m evals.nutribench --set full --variants base cot tool tool2 hybrid --workers 16
  echo "== done $(date) =="
} 2>&1 | tee results/log_nutribench_full.txt
