#!/bin/bash
# A 侧同步循环：收 B 的账 → 入库 → 出账 → wip 快照 → 上云。
# 一次约 40–80s（增量）；上一轮没跑完就跳过这轮（mkdir 锁兜底）。
#
# 前置：本仓库的 mem/*.py 拷到 ~/.batonpass/sync-tools/（或改下面的路径）；
#       bp-hub.py / wip-snapshot.sh 是自建的中继/快照脚本，不随本仓库分发。
set -uo pipefail
export PATH="$HOME/.local/bin:/usr/local/bin:/opt/homebrew/bin:$PATH"

# 必须用装了 batonpass 的解释器（系统 python3 没有这个包）
BP_PY="$HOME/.local/share/uv/tools/batonpass-cli/bin/python"
[ -x "$BP_PY" ] || BP_PY=python3

LOCK=/tmp/batonpass-sync-loop.lockdir
mkdir "$LOCK" 2>/dev/null || exit 0
trap 'rmdir "$LOCK" 2>/dev/null' EXIT

CH=~/batonpass-channel-enc
SRV=user@your-hub-server.example.com
LOG=~/.batonpass/logs/sync-loop.log
mkdir -p ~/.batonpass/logs
say() { echo "$(date '+%F %T') $*" >> "$LOG"; }
say "-- loop start"

# 0) 先收：把云端频道拉下来（B 的 device 目录在这里面），导入 B 的会话。
#    注意：两个方向的 rsync 都不许 --delete —— 云端是共享账本，删不得。
# 0a) rsync 直拷（A 是主，有 shell）
rsync -az "$SRV":~/clusters/example/channel/ "$CH"/ >>"$LOG" 2>&1 || say "rsync-down rc=$?"
batonpass sync pull "$CH" --tier 2 >>"$LOG" 2>&1 || say "pull rc=$?"
# 0b) 第二个集群：HTTP 镜像（bp-hub.py down），然后 pull
WK=~/.batonpass/clusters/work.key
if [ -f "$WK" ]; then
  export BATONPASS_KEY=$(cat "$WK")
  python3 ~/.batonpass/sync-tools/bp-hub.py down work >>"$LOG" 2>&1 || say "work-down rc=$?"
  batonpass sync pull ~/batonpass-channels/work --tier 1 >>"$LOG" 2>&1 || say "work-pull rc=$?"
  unset BATONPASS_KEY
fi

# 1) transcript 增量入库 + 索引
batonpass archive --level 1 >>"$LOG" 2>&1 || say "archive rc=$?"
batonpass index >>"$LOG" 2>&1 || say "index rc=$?"
# 归档是密集写入，WAL 会涨到上百 MB；每轮收一次，别让它留在磁盘上
sqlite3 ~/.batonpass/library.db "pragma wal_checkpoint(TRUNCATE);" >>"$LOG" 2>&1 || true

# 2) 加密频道（tier 0+1；正文按需在接棒/交回时定向深推）
batonpass sync push "$CH" --tier 2 >>"$LOG" 2>&1 || say "push rc=$?"

# 3) wip 工作现场快照（每个项目一条 wip/<machine>）；把要跟踪的仓库列在这里
for repo in "$HOME"/src/example-repo; do
  [ -d "$repo/.git" ] && ~/.batonpass/sync-tools/wip-snapshot.sh "$repo" >>"$LOG" 2>&1 || say "wip $repo rc=$?"
done

# 4) 上云（频道 + 仓库各自的远端）
rsync -az "$CH"/ "$SRV":~/clusters/example/channel/ >>"$LOG" 2>&1 || say "rsync-up rc=$?"
WK=~/.batonpass/clusters/work.key
if [ -f "$WK" ]; then
  export BATONPASS_KEY=$(cat "$WK")
  batonpass sync push ~/batonpass-channels/work --tier 1 >>"$LOG" 2>&1 || say "work-push rc=$?"
  python3 ~/.batonpass/sync-tools/bp-hub.py up work >>"$LOG" 2>&1 || say "work-up rc=$?"
  python3 ~/.batonpass/sync-tools/bp-hub.py report work >>"$LOG" 2>&1 || say "work-report rc=$?"
  # 控制台会话查看请求（export 回传）
  python3 ~/.batonpass/sync-tools/bp-hub.py views work 2>/dev/null | while IFS=$'\t' read -r VID SID PEEK; do
    [ -n "$VID" ] && [ -n "$SID" ] || continue
    TMPV=$(mktemp)
    if [ "$PEEK" = "true" ]; then
      python3 ~/.batonpass/sync-tools/bp-hub.py peek work "$SID" "$TMPV" >>"$LOG" 2>&1 || true
    else
      batonpass export "$SID" --text --out "$TMPV" >>"$LOG" 2>&1 || true
    fi
    [ -s "$TMPV" ] || printf '(本机无法导出该会话)' > "$TMPV"
    python3 ~/.batonpass/sync-tools/bp-hub.py view-done work "$VID" "$TMPV" >>"$LOG" 2>&1 || true
    rm -f "$TMPV"
  done
  unset BATONPASS_KEY
fi
git -C "$HOME"/src/example-repo fetch -q origin >>"$LOG" 2>&1 || true
# 每天扫一次本机新装的 AI 工具，自动加进适配器清单（--daily 会自己跳过）
"$BP_PY" ~/.batonpass/sync-tools/bp-autoadd.py --daily --quiet >>"$LOG" 2>&1 || true
# 每日记忆提炼（--daily 内部 20h 节流；提炼器每会话独立 commit）
"$BP_PY" ~/.batonpass/sync-tools/bp-digest.py --daily >>"$LOG" 2>&1 || true
# 遗忘巡检：报冷记忆数（90 天未命中降权 ×0.45，superseded 排除）
"$BP_PY" ~/.batonpass/sync-tools/bp-mem-search.py --forget >>"$LOG" 2>&1 || true
say "loop ok"
