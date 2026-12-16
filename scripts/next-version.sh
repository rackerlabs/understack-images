#!/usr/bin/env bash
# Print the next release tag: vYYYY.MM.N, where N counts up from 0 within the
# current (UTC) month. Reads tags from the local clone, so fetch tags first.
set -euo pipefail

prefix="v$(date -u +%Y.%m)."
last=$(git tag -l "${prefix}*" | sed "s/^${prefix}//" | grep -E '^[0-9]+$' | sort -n | tail -1 || true)
echo "${prefix}$(( 10#${last:--1} + 1 ))"
