#!/usr/bin/env bash
# Vocodeur du module Voix DMR : mbelib-neo 2.6.13 (GPL-2.0-or-later) compilé pour Linux x86-64 dans un Debian 11
# (glibc 2.31, donc accepté par les distributions plus récentes), puis embarqué dans voix_dmr.py.
# Prérequis : docker, ~/git/mbelib-neo (https://github.com/arancormonk/mbelib-neo), PFFFT (pffft-neo) et un
# CMake >= 3.20 autonome (roue pip « cmake » décompressée).
#   ./construire.sh dossier_pffft dossier_cmake
set -euo pipefail
ICI="$(cd "$(dirname "$0")" && pwd)"; PFFFT="$(realpath "$1")"; CMAKE="$(realpath "$2")"
T="$(mktemp -d)"; mkdir "$T/src" "$T/out"
git -C "${MBELIB_NEO:-$HOME/git/mbelib-neo}" archive "${MBELIB_TAG:-v2.6.13}" | tar x -C "$T/src"
docker run --rm --network none -v "$PFFFT:/pffft:ro" -v "$CMAKE:/cmake:ro" -v "$T/src:/src:ro" -v "$T/out:/out" \
  -v "$ICI/compiler.sh:/compiler.sh:ro" "${IMAGE:-php:7.4-cli}" bash /compiler.sh "$(id -u):$(id -g)"
python3 "$ICI/embarquer.py" "$T/out/libmbe-neo.so"
