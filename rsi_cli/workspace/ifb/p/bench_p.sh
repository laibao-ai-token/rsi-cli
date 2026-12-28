#!/bin/bash
# 用法：bash ifb/p/bench_p.sh {acc_p|prof_p|test_p|test_prof_p|rsipod_p}
# 服务定义在 serve_p.sh，这里只放请求配置和分派。
# test_prof_p 单次起服，依次跑 64K 和 4K，各自 1 预热 + 3 正式全部落盘后再依次采样。
# prof_p 直接对双场景采样；test_p 只做双场景性能测试，不做采样。
set -euo pipefail

mode="${1:-}"
case "${mode}" in
  acc_p|prof_p|test_p|test_prof_p|rsipod_p) ;;
  acc|prof|test|test_prof) mode="${mode}_p" ;;
  *) echo "用法: bash $0 {acc_p|prof_p|test_p|test_prof_p|rsipod_p}" >&2; exit 1 ;;
esac

client_script=$(realpath -e "${BASH_SOURCE[0]}")
workspace_script=$client_script
if [[ -n ${2:-} ]]; then
  workspace_script=$(realpath -e "$2")
fi
source "$(dirname "$workspace_script")/../runtime.sh"
ifb_init "$workspace_script" "$mode"

export BENCH_PROFILE=0
if [[ $mode == prof_p || $mode == test_prof_p ]]; then
  export BENCH_PROFILE=1
fi
# 默认保留原 test_prof_p 的留服行为，IFB_RSIPOD=0 可关闭。
export IFB_RSIPOD="${IFB_RSIPOD:-1}"
# Older Lane scripts hardcode the preload flag when sourced.
requested_preload=${PRELOAD_WEIGHTS:-0}
source "$(dirname "${script_path}")/serve_p.sh"
export PRELOAD_WEIGHTS="$requested_preload"
cp -- "$client_script" "$(dirname "${script_path}")/serve_p.sh" "${run_dir}/"

### 请求
# 精度评测
acc_cmd=(
  evalscope eval
  --model dsv41-flash
  --api-url http://127.0.0.1:1659/v1
  --api-key EMPTY
  --eval-type openai_api
  --generation-config '{"timeout":120000,"max_tokens":32768,"temperature":0,"top_p":0.95,"extra_body":{"chat_template_kwargs":{"enable_thinking":false}}}'
  --stream
  --eval-batch-size 32
  --timeout 600000
  --work-dir "${run_dir}"
  --datasets humaneval
  --seed 42
)

# 64K 和 4K 两个正式场景统一由前缀客户端执行。
if [[ $mode == prof_p || $mode == test_p || $mode == test_prof_p ]]; then
  cp -- "$(dirname "$client_script")/bench_prefix90.py" "$run_dir/"
  prefix_client=(
    python3 -u "$run_dir/bench_prefix90.py"
    --base-url http://127.0.0.1:1659 --model "$p_model_path" --served-model-name dsv41-flash
  )
fi

performance_args() {
  local dir=$1
  shift
  case_args=(
    --input-len "$1" --cached-tokens "$2" --num-prompts "$3" --max-concurrency "$4"
    --output-len "$5" --seed "$6" --timeout "$7" --warmup-rounds 1 --formal-rounds 3
    --warmup-output-file "$dir/warmup_result.json" --smoke-output-file "$dir/smoke_result.json"
  )
}

run_profile() {
  local name=$1 dir=$2
  local -a cmd=(
    "${prefix_client[@]}" --profile-only
    --input-len "$3" --cached-tokens "$4" --num-prompts "$5" --max-concurrency "$6"
    --output-len "$7" --seed "$8" --timeout "$9" --expected-traces 8
    --trace-dir "$run_dir/torch_profiler"
    --output-file "$dir/prof/bench_result.json"
  )
  if [[ $dir != "$run_dir" ]]; then
    cmd+=(--trace-output-dir "$dir/torch_profiler")
  fi
  printf '%s\n' "${cmd[@]}" > "$dir/prof_client_cmd.txt" || return 2
  ifb_run_client "$name" "${cmd[@]}"
}

run_warmup() {
  local name=$1 dir=$2
  shift 2
  local -a cmd=(
    "${prefix_client[@]}" --bench-only
    --input-len "$1" --cached-tokens "$2" --num-prompts "$3" --max-concurrency "$4"
    --output-len "$5" --seed "$6" --timeout "$7" --smoke-output-file "$dir/warmup_result.json"
  )
  printf '%s\n' "${cmd[@]}" > "$dir/warmup_cmd.txt"
  ifb_run_client "$name" "${cmd[@]}"
}

# 热切换只在验证入口启用。控制目录独立于 IFB 的公共产物目录。
if [[ "${mode}" == rsipod_p ]]; then
  trial_client="$(dirname "${script_path}")/rsipod_trial.py"
  [[ -r ${trial_client} && -r ${rsipod_repo}/repos/vllm/livelab/adapter/host.py ]] ||
    ifb_die 'RSI Box 源码或验证客户端不可读。'
  rsipod_private=$(mktemp -d /tmp/ifb-rsipod.XXXXXXXX)
  rsipod_cleanup() {
    local status=$? resolved
    trap - EXIT
    ( ifb_cleanup ) || true
    resolved=$(realpath -e -- "${rsipod_private}") || exit "${status}"
    if [[ ${resolved} == "${rsipod_private}" && ${resolved} =~ ^/tmp/ifb-rsipod\.[a-zA-Z0-9]{8}$ && -O ${resolved} ]]; then
      rm -rf -- "${resolved}" || true
    fi
    exit "${status}"
  }
  trap rsipod_cleanup EXIT
  (umask 077; mkdir -- "${rsipod_private}/ctl")
  export RSIPOD_BOOT_DIR="${rsipod_private}"
  export RSIPOD_KERNEL_DIR="${rsipod_private}/ctl"
  python3 "${trial_client}" bootstrap "${rsipod_private}"
  rsipod_cmd=(python3 -u "${trial_client}" run "${rsipod_repo}" "${RSIPOD_KERNEL_DIR}"
    "${run_dir}" "${p_model_path}" "${plugin_src}/hcu_vllm_das/fp4_indexer_lightop.py")
  cp -- "${trial_client}" "${run_dir}/"
fi

if [[ ${IFB_CLIENT_ONLY:-0} == 1 ]]; then
  [[ $mode == test_p ]] || ifb_die '仅性能验证可复用服务'
else
  ifb_start
fi
case "${mode}" in
  acc_p)
    ifb_run_client eval "${acc_cmd[@]}"
    ;;
  prof_p)
    mkdir -- "$run_dir/4k"
    run_warmup warmup "$run_dir" 65536 58880 64 16 1 42 900
    run_warmup 4k/warmup "$run_dir/4k" 4096 0 128 16 1 42 900
    mkdir -- "$run_dir/prof" "$run_dir/4k/prof" "$run_dir/4k/torch_profiler"
    rc=0
    run_profile prof "$run_dir" 65536 58880 64 16 1 42 900 || rc=$?
    if (( rc > 1 )); then exit "$rc"; fi
    run_profile 4k/prof "$run_dir/4k" 4096 0 128 16 1 42 900 || rc=$?
    exit "$rc"
    ;;
  test_p|test_prof_p)
    long=(65536 58880 64 16 1 42 900)
    short=(4096 0 128 16 1 42 900)
    mkdir -- "$run_dir/4k"
    performance_args "$run_dir" "${long[@]}"
    cmd=("${prefix_client[@]}" --bench-only "${case_args[@]}")
    performance_args "$run_dir/4k" "${short[@]}"
    cmd+=(--next-case "${case_args[@]}")
    printf '%s\n' "${cmd[@]}" > "$run_dir/bench_cmd.txt"
    ifb_run_client smoke_serve "${cmd[@]}"

    # Freeze the probe log boundary after the performance stage.
    stat -c %s "$service_log" > "$run_dir/performance.complete"
    echo 'IFB_PERFORMANCE_COMPLETE'
    if [[ $mode == test_prof_p ]]; then
      mkdir -- "$run_dir/prof" "$run_dir/4k/prof" "$run_dir/4k/torch_profiler"
      rc=0
      run_profile prof "$run_dir" "${long[@]}" || rc=$?
      if (( rc > 1 )); then exit "$rc"; fi
      run_profile 4k/prof "$run_dir/4k" "${short[@]}" || rc=$?
      exit "$rc"
    fi
    ;;
  rsipod_p)
    ifb_run_client rsipod_trial "${rsipod_cmd[@]}"
    ;;
esac
