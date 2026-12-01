#!/bin/bash
# 下载中国菜谱营养数据（Scientific Data 2026，3,302 道中国菜，CC BY 4.0，figshare 29977027）
cd "$(dirname "$0")"
mkdir -p data/cn_recipes
for id_name in "57756373 Nutritional_content-unit.xlsx" "57756370 Environmental_footprint-unit.xlsx" "57756376 Price-content.xlsx" "57391777 Calculation.py" "57391774 Cooking.py" "57391789 Type_and_unit.xlsx"; do
  set -- $id_name
  [ -s "data/cn_recipes/$2" ] || curl -sL -o "data/cn_recipes/$2" "https://ndownloader.figshare.com/files/$1"
  echo "ok $2"
done
.venv/bin/python -c "import openpyxl" 2>/dev/null || .venv/bin/pip install -q openpyxl
ls -la data/cn_recipes > data/cn_recipes/_done.txt
