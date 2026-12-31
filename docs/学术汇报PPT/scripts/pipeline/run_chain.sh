#!/usr/bin/env bash
# 顺序执行：GPU 引擎跑演示集 → GPU 建库 + 查询 → CPU 引擎计时（避免多进程并发争抢 CUDA）
set -u
ROOT="/d/CodeWork/copycatch"
W="C:/Users/liuda/AppData/Local/Temp/cc_ppt"
LIB="$W/cc_lib"
LOG="$W/chain.log"
: > "$LOG"
cd "$ROOT"

echo "=== [a] GPU demo_batch" >> "$LOG"
rm -rf /tmp/cc_ppt/run_gpu
T0=$SECONDS; python copycatch_engine.py --input "$W/demo_batch" --outdir "$W/run_gpu" --device auto > /tmp/cc_ppt/run_gpu.log 2>&1
echo "[a] elapsed=$((SECONDS-T0))s exit=$? $(tail -1 /tmp/cc_ppt/run_gpu.log | tr -d '\r' | tail -c 120)" >> "$LOG"

imp() { # name path label
  echo "=== [b] import $3" >> "$LOG"
  python copycatch_engine.py --outdir "$W/run_lib_imp" --db "$LIB" --db-import "$2" --source-name "$3" --device auto > /tmp/cc_ppt/imp_$1.log 2>&1
  echo "[b] $3 exit=$? $(tail -1 /tmp/cc_ppt/imp_$1.log | tr -d '\r' | tail -c 300)" >> "$LOG"
}
#imp A "$W/lib_src/A_投稿稿件PDF/Demo_投稿稿件.pdf" "投稿稿件（PDF）"
#imp B "$W/lib_src/B_已发表图集" "已发表图集"
#imp C "$W/lib_src/C_补充材料PPTX/Demo_补充材料.pptx" "补充材料（PPTX）"
#imp D "$W/lib_src/D_大数据集/FigS1_多通道脑切片拼图.png" "大数据集（32MP）"

python copycatch_engine.py --outdir "$W/run_lib_ls" --db "$LIB" --db-sources > /tmp/cc_ppt/lib_sources.log 2>&1
echo "[b] sources exit=$?" >> "$LOG"

q() { # key file
  rm -rf "$W/run_q_$1"
  python copycatch_engine.py --outdir "$W/run_q_$1" --db "$LIB" --db-query "$2" --top-k 8 --device auto > /tmp/cc_ppt/q_$1.log 2>&1
  echo "[c] query $1 exit=$? $(tail -1 /tmp/cc_ppt/q_$1.log | tr -d '\r' | tail -c 200)" >> "$LOG"
}
for f in "$W"/query/*; do
  k=$(basename "$f" | sed "s/查询//" | cut -c1)
  q "$k" "$f"
done

echo "=== [d] CPU onefile exe demo_batch (timing)" >> "$LOG"
rm -rf /tmp/cc_ppt/run_cpu
T0=$SECONDS; ./dist/copycatch_engine.exe --input "$W/demo_batch" --outdir "$W/run_cpu" > /tmp/cc_ppt/run_cpu.log 2>&1
echo "[d] elapsed=$((SECONDS-T0))s exit=$?" >> "$LOG"
tail -3 /tmp/cc_ppt/run_cpu.log | tr -d '\r' | tail -c 300 >> "$LOG"
echo "=== DONE ===" >> "$LOG"
