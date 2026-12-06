#!/bin/zsh
# 活動當天啟動網站：先備份資料庫，再啟動，並讓 Mac 在開著的期間不會自己睡著。
# 用法：在「終端機」執行 ./start.sh；要關掉按 Ctrl + C。說明見「啟動說明.md」。
cd "$(dirname "$0")"
if lsof -nP -iTCP:8000 -sTCP:LISTEN >/dev/null 2>&1; then
  echo "⚠️  網站已經在別的地方跑了（8000 埠被佔用），不用再開一次。"
  echo "   如果確定要重開，先到原本那個視窗按 Ctrl + C 關掉。"
  exit 1
fi
if [ -f instance/bets.db ] && [ -d .venv ]; then
  .venv/bin/python -c "import db; print('已備份資料庫：', db.backup('start'))"
fi
exec caffeinate -is ./run.sh
