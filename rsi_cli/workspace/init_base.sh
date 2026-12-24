#!/usr/bin/env bash
set -euo pipefail
[[ $# == 1 ]] || { echo "用法: $0 <root>" >&2; exit 1; }
export PYTHONPATH="$(dirname "$(realpath "$0")")/../..:${PYTHONPATH:-}"
exec python3.11 -B -c 'from rsi_cli.cli import main; raise SystemExit(main())' workspace init-ifb base --root "$1" --apply
