#!/bin/zsh
# 活動當天開對外網址（ngrok）。網址寫在 .env 的 NGROK_URL（這個檔不會上傳到 GitHub）。
# 網址也會寫進 instance/public_url.txt，在本機開後台時，「玩家與專屬連結」一樣顯示對外的連結。
# 用法：在另一個「終端機」視窗執行 ./tunnel.sh；要關掉按 Ctrl + C。說明見「啟動說明.md」。
cd "$(dirname "$0")"
[ -f .env ] && source .env
if [ -z "$NGROK_URL" ]; then
  echo "⚠️  找不到 NGROK_URL。請在專案資料夾建立 .env，內容寫一行："
  echo "   NGROK_URL=https://你的網址.ngrok.app"
  exit 1
fi
mkdir -p instance
echo "$NGROK_URL" > instance/public_url.txt
echo "對外網址：$NGROK_URL"
# .env 有 NGROK_AUTHTOKEN 就不讀這台電腦的 ngrok 設定檔，不然設定檔裡的 token 會蓋過它
if [ -n "$NGROK_AUTHTOKEN" ]; then
  echo 'version: "3"' > instance/ngrok.yml
  conf=(--config instance/ngrok.yml)
fi
exec ngrok http 8000 --url "$NGROK_URL" $conf --log stdout --log-level warn
