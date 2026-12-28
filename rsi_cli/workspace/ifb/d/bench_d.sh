#!/bin/bash
# 用法：bash ifb/d/bench_d.sh {acc_d|prof_d|test_d|test_prof_d|rsipod_d|rsipod_graph_d|rsipod_control_d}
#       IFB_RSIPOD=1 bash ifb/d/bench_d.sh {test_prof_d|prof_d|test_d}  # 启用热更新，成功后保留服务
# test_d 和 test_prof_d 共用两组性能测试。prof_d 同服直接抓两组 Prof。
set -euo pipefail

mode="${1:-}"
case "${mode}" in
  acc_d|prof_d|test_d|test_prof_d|rsipod_d|rsipod_graph_d|rsipod_control_d) ;;
  acc|prof|test|test_prof) mode="${mode}_d" ;;
  *) echo "用法: bash $0 {acc_d|prof_d|test_d|test_prof_d|rsipod_d|rsipod_graph_d|rsipod_control_d}" >&2; exit 1 ;;
esac

client_script=$(realpath "${BASH_SOURCE[0]}")
workspace_script=$client_script
if [[ -n ${2:-} ]]; then
  workspace_script=$(realpath -e "$2")
fi
source "$(dirname "$workspace_script")/../runtime.sh"
ifb_init "$workspace_script" "$mode"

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
serve_script="$(dirname "${script_path}")/serve_d.sh"
# Legacy workspaces select DecodeBenchConnector and synthetic DSpark under bench_d.
if [[ $mode == test_d ]] && grep -Fq '|bench_d|' "$serve_script"; then
  run_mode=bench_d
fi
# Older Lane scripts hardcode the preload flag when sourced.
requested_preload=${PRELOAD_WEIGHTS:-0}
source "$serve_script"
export PRELOAD_WEIGHTS="$requested_preload"
cp -- "$client_script" "$serve_script" "${run_dir}/"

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
if [[ $mode == test_d || $mode == prof_d || $mode == test_prof_d ]]; then
  cp -- "$(dirname "$client_script")"/{decode_suite,decode_trace}.py "$run_dir/"
fi

# ---- 以下固定执行，不要改 ----
if [[ ${IFB_CLIENT_ONLY:-0} == 1 ]]; then
  [[ $mode == test_d ]] || ifb_die '仅性能验证可复用服务'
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
  prof_d|test_d|test_prof_d)
    ifb_run_client suite env PYTHONHASHSEED=0 python3 -u "$run_dir/decode_suite.py" "$mode" "$run_dir" "${bench_common[@]}"
    ;;
esac
