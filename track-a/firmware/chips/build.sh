#!/usr/bin/env bash
# Builds every *.chip.wasm that wokwi.toml loads (gp2y1010, max4466, cap-220uf). Needs only
# `uv`: the ziglang wheel bundles clang, wasm-ld and a WASI libc, so nothing is
# installed globally. Run from anywhere: ./chips/build.sh
# -mexec-model=reactor: a library with no `main`; Wokwi calls the exported chipInit.
set -euo pipefail
cd "$(dirname "$0")"
for chip in gp2y1010 max4466 cap-220uf; do
  uv run --no-project --with ziglang==0.14.1 python -m ziglang cc \
    -target wasm32-wasi -mexec-model=reactor -O2 -Werror \
    -Wl,--import-memory -Wl,--export-table -Wl,--no-entry \
    -o "${chip}.chip.wasm" "${chip}.chip.c"
  echo "built chips/${chip}.chip.wasm"
done
