#!/bin/bash
# 双击运行：中国菜测试（Scientific Data 2026，3,302 道菜里随机 400 道 × 2 种中文问法），先要跑过 fetch_cn.command
cd "$(dirname "$0")"
mkdir -p results
{
  echo "== $(date) =="
  .venv/bin/python -c "import openpyxl" 2>/dev/null || .venv/bin/pip install -q openpyxl
  .venv/bin/python -u -m evals.cn_recipes --n 400 --variants base cot app tool3 hybrid3 --workers 12
  echo "== done $(date) =="
} 2>&1 | tee results/log_cn.txt
