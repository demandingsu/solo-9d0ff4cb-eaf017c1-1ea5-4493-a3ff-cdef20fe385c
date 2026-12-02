#!/usr/bin/env bash
# 手动实测脚本：
#   scripts/demo.sh overlap    $BASE_URL   —— 两次换装撞时，验证最小补时与不重叠起止秒
#   scripts/demo.sh dense      $BASE_URL   —— 100 条密集等效提示有解，验证压缩搜索与 search_stats
#   scripts/demo.sh dense-bad  $BASE_URL   —— 100 条密集提示无解（缺口超过 3 处×20 秒），验证原因
#   scripts/demo.sh update     $BASE_URL   —— 排程期间更新试穿时长，验证按新时长出结果（需 JOB_DELAY>0）
#   scripts/demo.sh stale      $BASE_URL   —— 结果发出后改时长，验证 stale 与重排提示
set -euo pipefail

BASE="${2:-http://127.0.0.1:8000}"
j() { python3 -c "import sys,json;print(json.dumps(json.load(sys.stdin),ensure_ascii=False,indent=2))"; }
# Compact view for the dense demos: key decision fields + timeline head/tail.
summary() {
  python3 -c '
import sys, json
b = json.load(sys.stdin)
tl = b.get("timeline", [])
print(json.dumps({
  "id": b.get("id"), "status": b.get("status"),
  "total_extra": b.get("total_extra"), "extras": b.get("extras"),
  "permutation": b.get("permutation"), "assignments": b.get("assignments"),
  "search_stats": b.get("search_stats"), "reasons": b.get("reasons"),
  "timeline_first3": tl[:3], "timeline_last3": tl[-3:], "timeline_len": len(tl),
}, ensure_ascii=False, indent=2))
'
}
wait_job() {
  local id="$1"
  for _ in $(seq 1 100); do
    body="$(curl -s "$BASE/api/schedules/$id")"
    st="$(printf '%s' "$body" | python3 -c "import sys,json;print(json.load(sys.stdin)['status'])")"
    if [ "$st" != "pending" ] && [ "$st" != "running" ]; then printf '%s' "$body"; return 0; fi
    sleep 0.1
  done
  echo "job $id timed out" >&2; return 1
}

clean_changes() {
  for id in $(curl -s "$BASE/api/changes" | python3 -c "import sys,json;print(' '.join(str(c['id']) for c in json.load(sys.stdin)))"); do
    curl -s -X DELETE "$BASE/api/changes/$id" >/dev/null
  done
}

seed() {
  # clean slate for repeatable manual runs
  clean_changes
  curl -s -X PUT "$BASE/api/cues" -H 'Content-Type: application/json' \
    -d '{"cues":[{"scheduled_second":0,"extra_cap":20},{"scheduled_second":20,"extra_cap":20},{"scheduled_second":50,"extra_cap":20}]}' >/dev/null
}

seed_dense() {
  # 100 cues at 10-second spacing, every cue allowing 20s extra. Cues 2..100
  # lie in the same equivalence segment between exit cue 1 and return cue 100.
  clean_changes
  curl -s -X PUT "$BASE/api/cues" -H 'Content-Type: application/json' \
    -d "$(python3 -c 'import json; n=100; print(json.dumps({"cues":[{"scheduled_second":i*10,"extra_cap":20} for i in range(n)]}))')" >/dev/null
}

case "${1:-}" in
  overlap)
    seed
    curl -s -X POST "$BASE/api/changes" -H 'Content-Type: application/json' \
      -d '{"actor":"甲","exit_cue":1,"return_cue":3,"duration_seconds":30}' | j
    curl -s -X POST "$BASE/api/changes" -H 'Content-Type: application/json' \
      -d '{"actor":"乙","exit_cue":1,"return_cue":3,"duration_seconds":30}' | j
    jid="$(curl -s -X POST "$BASE/api/schedules" | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])")"
    wait_job "$jid" | j
    ;;
  dense)
    seed_dense
    # window cue1->cue100 = 990s; duration 1000 -> exactly 10s extra needed.
    curl -s -X POST "$BASE/api/changes" -H 'Content-Type: application/json' \
      -d '{"actor":"甲","exit_cue":1,"return_cue":100,"duration_seconds":1000}' | j
    jid="$(curl -s -X POST "$BASE/api/schedules" | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])")"
    echo ">> 100 条密集提示，任务 #$jid；预期总补时 10、补时点 cue2=10、search_stats.effect_vectors_enumerated=1"
    wait_job "$jid" | summary
    ;;
  dense-bad)
    seed_dense
    # window 990; duration 1051 -> deficit 61 > max 3*20=60 -> infeasible.
    curl -s -X POST "$BASE/api/changes" -H 'Content-Type: application/json' \
      -d '{"actor":"甲","exit_cue":1,"return_cue":100,"duration_seconds":1051}' | j
    jid="$(curl -s -X POST "$BASE/api/schedules" | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])")"
    echo ">> 100 条密集提示（无解），任务 #$jid；预期 infeasible 且 reasons 给出 60 秒上限与 1 秒缺口"
    wait_job "$jid" | summary
    ;;
  update)
    seed
    cid="$(curl -s -X POST "$BASE/api/changes" -H 'Content-Type: application/json' \
      -d '{"actor":"甲","exit_cue":1,"return_cue":3,"duration_seconds":40}' \
      | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])")"
    jid="$(curl -s -X POST "$BASE/api/schedules" | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])")"
    echo ">> 排程进行中，把试穿时长从 40s 改为 55s"
    curl -s -X PATCH "$BASE/api/changes/$cid" -H 'Content-Type: application/json' \
      -d '{"duration_seconds":55}' | j
    wait_job "$jid" | j
    ;;
  stale)
    seed
    cid="$(curl -s -X POST "$BASE/api/changes" -H 'Content-Type: application/json' \
      -d '{"actor":"甲","exit_cue":1,"return_cue":3,"duration_seconds":40}' \
      | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])")"
    jid="$(curl -s -X POST "$BASE/api/schedules" | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])")"
    wait_job "$jid" >/dev/null
    echo ">> 结果已发出，把试穿时长改为 55s"
    curl -s -X PATCH "$BASE/api/changes/$cid" -H 'Content-Type: application/json' \
      -d '{"duration_seconds":55}' >/dev/null
    curl -s "$BASE/api/schedules/$jid" | j
    echo ">> 重新排程"
    nid="$(curl -s -X POST "$BASE/api/schedules" | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])")"
    wait_job "$nid" | j
    ;;
  *) echo "usage: $0 {overlap|dense|dense-bad|update|stale} [BASE_URL]" >&2; exit 1;;
esac
