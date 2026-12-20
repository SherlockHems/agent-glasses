#!/bin/sh
# 不依赖真机、不联网、不花钱的测试全跑一遍。日志在 brain/logs/_tests/。 --e2e 再加端到端（要 whisper.cpp，几分钟）。
cd "$(dirname "$0")/.." || exit 1
export AGENT_GLASSES_CONFIG="$PWD/config.example.toml"; unset AGENT_GLASSES_PROXY   # 测试只认样例，不受你自己的 config.toml 影响
TMPDIR="$(mktemp -d "${TMPDIR:-/tmp}/agent-glasses-tests.XXXXXX")" || exit 1; export TMPDIR     # 临时文件全放这里，跑完整个删掉
trap 'rm -rf "$TMPDIR"' EXIT; trap 'exit 130' INT TERM
L=logs/_tests; mkdir -p $L; bad=0
T="test_units test_modes test_think_flow test_walk test_rec test_remote test_scene_frames test_voice_queue test_lens_keys test_pages"
[ "$1" = "--e2e" ] && T="test_mock_plumbing test_scene_e2e test_walk_e2e test_modes_e2e test_remote_e2e"
for t in $T; do
  [ -f tests/$t.py ] || continue
  if python3 tests/$t.py >$L/$t.log 2>&1; then r=PASS; else r=FAIL; bad=1; fi
  printf '%-20s %s  %s\n' "$t" "$r" "$(grep -E '^(Ran|OK|FAILED)' $L/$t.log | tr '\n' ' ')"
done
if [ "$1" != "--e2e" ]; then                       # 意识流：假时钟、假模型
  if python3 stream/tests/test_stream.py >$L/test_stream.log 2>&1; then r=PASS; else r=FAIL; bad=1; fi
  printf '%-20s %s  %s\n' test_stream "$r" "$(grep -E '^(Ran|OK|FAILED)' $L/test_stream.log | tr '\n' ' ')"
fi
exit $bad
