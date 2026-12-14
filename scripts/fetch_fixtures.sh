#!/usr/bin/env sh
set -eu
cd "$(dirname "$0")/.."
if [ -e data/invoices ]; then
  echo "data/invoices already exists; leaving it unchanged"
  exit 0
fi
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
git init -q "$tmp"
git -C "$tmp" fetch -q --depth 1 https://github.com/galatiq-ai/galatiq-case-invoices.git 2f150152b962ccd24b35e515e56b04f673d410bc
mkdir -p data
git -C "$tmp" archive FETCH_HEAD data/invoices | tar -x
