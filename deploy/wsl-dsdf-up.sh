#!/usr/bin/env bash
# 兼容入口：DSDF 8772 独立启停，实际脚本在 deploy/dev/wsl-dsdf-up.sh。
exec bash "$(cd "$(dirname "$0")" && pwd)/dev/wsl-dsdf-up.sh" "$@"
