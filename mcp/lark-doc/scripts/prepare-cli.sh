#!/usr/bin/env bash
set -euo pipefail
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
LARK_CLI_SERVICE=lark-doc exec bash "$script_dir/../../lark-cli-mcp/scripts/prepare-cli.sh" "$@"
