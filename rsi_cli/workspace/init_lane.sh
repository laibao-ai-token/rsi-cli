#!/usr/bin/env bash
set -euo pipefail
[[ ( $# == 2 || $# == 3 ) && $1 =~ ^(prefill|decode)$ ]] || { echo "用法: $0 {prefill|decode} <lane> [root]" >&2; exit 1; }
export PYTHONPATH="$(dirname "$(realpath "$0")")/../..:${PYTHONPATH:-}"
exec python3.11 -B -c 'from rsi_cli.cli import main; raise SystemExit(main())' workspace init-ifb "$1" "$2" --root "${3:-$PWD}" --apply
