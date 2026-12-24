#!/bin/bash
# 用法：bash ifb/d/bench_d.sh {acc_d|bench_d|prof_d|test_d|test_prof_d|rsipod_d|rsipod_graph_d|rsipod_control_d}
#       IFB_RSIPOD=1 bash ifb/d/bench_d.sh {test_prof_d|prof_d|bench_d}  # 启用热更新，成功后保留服务
# bench_d 和 test_prof_d 共用四场景性能测试。test_prof_d 同服再跑四组 Prof。
# test_d 和 prof_d 保留单场景入口。
set -euo pipefail

mode="${1:-}"
case "${mode}" in
  acc_d|bench_d|prof_d|test_d|test_prof_d|rsipod_d|rsipod_graph_d|rsipod_control_d) ;;
  acc|bench|prof|test|test_prof) mode="${mode}_d" ;;
  *) echo "用法: bash $0 {acc_d|bench_d|prof_d|test_d|test_prof_d|rsipod_d|rsipod_graph_d|rsipod_control_d}" >&2; exit 1 ;;
esac

source "$(dirname "$(realpath "${BASH_SOURCE[0]}")")/../runtime.sh"
ifb_init "${BASH_SOURCE[0]}" "${mode}"

if [[ "${mode}" == prof_d || "${mode}" == test_prof_d ]]; then
  export BENCH_PROFILE=1
else
  export BENCH_PROFILE=0
fi
export IFB_RSIPOD="${IFB_RSIPOD:-0}"
if [[ ${mode} == rsipod_d || ${mode} == rsipod_graph_d ]]; then
  RSIPOD_BOOT_DIR=$(mktemp -d /tmp/ifb-d-rsipod.XXXXXXXX)
  rsipod_cleanup() {
    local status=$? resolved
    trap - EXIT
    (ifb_cleanup) || true
    resolved=$(realpath -e -- "${RSIPOD_BOOT_DIR}") || exit "${status}"
    if [[ ${resolved} == "${RSIPOD_BOOT_DIR}" && ${resolved} =~ ^/tmp/ifb-d-rsipod\.[a-zA-Z0-9]{8}$ && -O ${resolved} ]]; then
      rm -rf -- "${resolved}" || true
    fi
    exit "${status}"
  }
  trap rsipod_cleanup EXIT
  export RSIPOD_ROOT RSIPOD_BOOT_DIR
  (umask 077; mkdir -- "${RSIPOD_BOOT_DIR}/ctl"
    printf '%s\n' 'from hcu_adapter.infra.bootstrap import install' 'install()' 'import adapter.host' > "${RSIPOD_BOOT_DIR}/sitecustomize.py")
  install -m 0644 -- "$(dirname "${script_path}")/rsipod_trial.py" "${run_dir}/rsipod_trial.py"
  if [[ ${mode} == rsipod_graph_d ]]; then
    install -m 0644 -- "$(dirname "${script_path}")/rsipod_graph_trial.py" "${run_dir}/rsipod_graph_trial.py"
    sha256sum "${RSIPOD_ROOT}"/repos/vllm/livelab/adapter/{dp.py,dp_graph_probe.py,worker_ext.py,recapture.py} \
      "${run_dir}"/rsipod_graph_trial.py > "${run_dir}/candidate.sha256"
  fi
fi
source "$(dirname "${script_path}")/serve_d.sh"
cp -- "${script_path}" "$(dirname "${script_path}")/serve_d.sh" "${run_dir}/"

### 请求
# 精度评测
acc_cmd=(
  evalscope eval
  --model dsv41-flash-d
  --api-url http://127.0.0.1:6543/v1
  --api-key EMPTY
  --eval-type openai_api
  --generation-config '{"timeout":120000,"max_tokens":32768,"temperature":0,"top_p":0.95,"extra_body":{"chat_template_kwargs":{"enable_thinking":false}}}'
  --stream
  --eval-batch-size 32
  --timeout 600000
  --limit 164
  --work-dir "${run_dir}"
  --datasets humaneval
  --seed 42
)

bench_common=(
  env PYTHONHASHSEED=0 vllm bench serve
  --backend openai
  --host 127.0.0.1
  --port 6543
  --endpoint /v1/completions
  --model dsv41-flash-d
  --tokenizer "$d_model_path"
  --dataset-name timed_trace
  --no-self-timed
  --extra-body '{"add_special_tokens":false}'
  --num-warmups 0
  --metric-percentiles 95,99
  --request-rate inf
  --ignore-eos
  --disable-tqdm
  --save-result
)
if [[ $mode == bench_d || $mode == test_prof_d ]]; then
  cp -- "$(dirname "$script_path")"/{decode_suite,decode_trace}.py "$run_dir/"
elif [[ $mode == prof_d || $mode == test_d ]]; then
  bench_concurrency=64
  bench_trace="$run_dir/decode_token_ids.jsonl"
  for ((request_index=0; request_index<96; request_index++)); do
    printf '{"timestamp":0,"input_length":131072,"output_length":1024,"hash_ids":[%d]}\n' "$request_index"
  done > "$bench_trace"
  bench_common+=(
    --dataset-path "$bench_trace"
    --timed-trace-chunk-hash-size 131072
    --num-prompts 96 --max-concurrency "$bench_concurrency" --seed 0
  )
  if [[ $mode == prof_d ]]; then
    bench_cmd=("${bench_common[@]}" --result-dir "$run_dir" --result-filename bench_result.json)
    printf '%s\n' "${bench_cmd[@]}" > "$run_dir/bench_cmd.txt"
  else
    mkdir -- "$run_dir/test"
    test_cmd=("${bench_common[@]}" --result-dir "$run_dir/test" --result-filename test_result.json)
    printf '%s\n' "${test_cmd[@]}" > "$run_dir/test_cmd.txt"
  fi
fi

# 仅在有请求进入 Decode 稳态窗口后触发服务端 /start_profile（delay_iterations=0），避免抓在开头 Prefill 爬坡段。
ifb_run_mid_profile_bench() {
  local metrics_url="http://127.0.0.1:6543/metrics"
  local start_url="http://127.0.0.1:6543/start_profile"
  local stop_url="http://127.0.0.1:6543/stop_profile"
  local base_stats base_ttft base_done
  base_stats=$(curl --noproxy '*' -fsS --max-time 2 "${metrics_url}" 2>/dev/null | awk '
    /^vllm:time_to_first_token_seconds_count\{/ { ttft += $NF + 0; }
    /^vllm:request_success_total\{/ { done_c += $NF + 0; }
    END { printf "%d %d\n", ttft + 0, done_c + 0; }
  ') || true
  read -r base_ttft base_done <<< "${base_stats:-0 0}"

  "$@" &
  local bench_pid=$!
  local prof_started=0 active_seen=0 active_secs=0
  local target_in_decode=$(( bench_concurrency * 7 / 8 ))
  local half_in_decode=$(( bench_concurrency / 2 ))
  local stats sum_r ttft_c done_c delta_ttft delta_done in_decode

  while kill -0 "${bench_pid}" 2>/dev/null; do
    if ((prof_started == 0)); then
      stats=$(curl --noproxy '*' -fsS --max-time 2 "${metrics_url}" 2>/dev/null | awk '
        /^vllm:num_requests_running\{/ { sum_r += $NF + 0; }
        /^vllm:time_to_first_token_seconds_count\{/ { ttft += $NF + 0; }
        /^vllm:request_success_total\{/ { done_c += $NF + 0; }
        END { printf "%d %d %d\n", sum_r + 0, ttft + 0, done_c + 0; }
      ') || true
      read -r sum_r ttft_c done_c <<< "${stats:-0 0 0}"
      delta_ttft=$(( ttft_c - base_ttft ))
      delta_done=$(( done_c - base_done ))
      in_decode=$(( delta_ttft - delta_done ))
      if ((sum_r > 0 || delta_ttft > 0)); then
        active_seen=1
        active_secs=$((active_secs + 1))
      fi
      if ((active_seen == 1 && (in_decode >= target_in_decode || (active_secs >= 30 && in_decode >= half_in_decode) || active_secs >= 45))); then
        printf '[mid-profile] 触发 /start_profile: active_secs=%d sum_running=%d delta_ttft=%d delta_done=%d in_decode=%d\n' \
          "${active_secs}" "${sum_r}" "${delta_ttft}" "${delta_done}" "${in_decode}" >&2
        curl --noproxy '*' -fsS --max-time 5 -X POST "${start_url}" \
          -H 'Content-Type: application/json' -d '{"delay_iterations":0}' >/dev/null || true
        prof_started=1
        sleep 4
        curl --noproxy '*' -fsS --max-time 5 -X POST "${stop_url}" >/dev/null || true
      fi
    fi
    sleep 1
  done
  wait "${bench_pid}"
}
# ---- 以下固定执行，不要改 ----
if [[ ${IFB_CLIENT_ONLY:-0} == 1 ]]; then
  [[ $mode == bench_d ]] || ifb_die '仅性能验证可复用服务'
else
  ifb_start
fi
case "${mode}" in
  rsipod_control_d)
    curl --noproxy '*' --max-time 10 -fsS http://127.0.0.1:6543/v1/models > "${run_dir}/ready.json"
    ;;
  rsipod_graph_d)
    ifb_run_client rsipod_graph_trial env PYTHONPATH="${RSIPOD_ROOT}/repos/vllm/livelab:${RSIPOD_ROOT}/core/livelab" \
      python3 -u "${run_dir}/rsipod_graph_trial.py" "${RSIPOD_BOOT_DIR}/ctl" "${run_dir}"
    ;;
  rsipod_d)
    ifb_run_client rsipod_trial env PYTHONPATH="${RSIPOD_ROOT}/repos/vllm/livelab:${RSIPOD_ROOT}/core/livelab" \
      python3 -u "$(dirname "${script_path}")/rsipod_trial.py" "${RSIPOD_BOOT_DIR}/ctl" "${run_dir}"
    ;;
  acc_d)
    ifb_run_client eval "${acc_cmd[@]}"
    ;;
  bench_d|test_prof_d)
    ifb_run_client suite python3 -u "$run_dir/decode_suite.py" "$mode" "$run_dir" "${bench_common[@]}"
    ;;
  prof_d)
    ifb_run_client bench_serve ifb_run_mid_profile_bench "${bench_cmd[@]}"
    ;;
  test_d)
    ((${#test_cmd[@]} > 0)) || ifb_die '请先填写 test_cmd。'
    ifb_run_client test "${test_cmd[@]}"
    ;;
esac
