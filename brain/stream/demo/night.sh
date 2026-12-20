#!/bin/sh
# 把意识流、喂料、浏览器页一起挂到后台。关掉终端也不会断。
#   sh brain/stream/demo/night.sh start|status|stop|stats [流目录]      默认目录 brain/state/stream_demo
# 中途程序改了要重来：先 stop，把旧目录改个名留着，再 start，新目录从零计时。
HERE="$(cd "$(dirname "$0")" && pwd)"; BRAIN="$(cd "$HERE/../.." && pwd)"; REPO="$(cd "$BRAIN/.." && pwd)"
D="${2:-$BRAIN/state/stream_demo}"
mkdir -p "$D"; D="$(cd "$D" && pwd)"

up() { [ -f "$D/$1.pid" ] && kill -0 "$(cat "$D/$1.pid")" 2>/dev/null; }
go() {   # go 名字 命令……
  n=$1; shift
  if up "$n"; then echo "$n 已经在跑（$(cat "$D/$n.pid")）"; return; fi
  # setsid：自成一个会话，启动它的终端或程序没了也不受牵连
  nohup python3 -c 'import os,sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])' "$@" >>"$D/$n.out" 2>&1 </dev/null &
  echo $! >"$D/$n.pid"; echo "$n 起来了（$!）"
}
case "$1" in
start)
  sed "s|{ROOT}|$D|" "$HERE/demo.toml" >"$D/demo.toml"
  python3 "$HERE/feeder.py" "$D" --seed-only
  go mirror python3 "$REPO/hud_mirror/server.py" --port 8799 --stream "$D"
  go stream python3 "$BRAIN/run.py" --stream --stream-dir "$D" --config "$D/demo.toml" --grants "$BRAIN/stream/grants.example.toml"
  until grep -q '"kind": "start"' "$D/stream.jsonl" 2>/dev/null || ! up stream; do sleep 1; done
  go feeder python3 "$HERE/feeder.py" "$D"
  echo "看它：http://127.0.0.1:8799/stream.html" ;;
status)
  for n in stream feeder mirror; do if up $n; then echo "$n 在跑（$(cat "$D/$n.pid")）"; else echo "$n 没在跑"; fi; done
  tail -n 3 "$D/journal/$(date +%F).md" ;;
stop)
  for n in feeder stream mirror; do if up $n; then kill "$(cat "$D/$n.pid")" && echo "$n 停了"; fi; done ;;
stats) python3 "$BRAIN/stream/stats.py" "$D" ;;
*) sed -n 2,4p "$0" ;;
esac
