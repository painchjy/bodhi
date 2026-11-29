#!/usr/bin/env bash
# 兼容入口：实际脚本已移到 deploy/dev/wsl-up.sh；DSDF 8772 请用 deploy/dev/wsl-dsdf-up.sh。
exec bash "$(cd "$(dirname "$0")" && pwd)/dev/wsl-up.sh" "$@"
