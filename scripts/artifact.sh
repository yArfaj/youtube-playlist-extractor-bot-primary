#!/usr/bin/env bash
# Seal / open the files speed.yml passes between its runners as artifacts.
#
# In a public repository anyone signed in to GitHub can download a run's
# artifacts until they are deleted, and these hold the user's video. So
# they travel encrypted (AES-256, keyed off ARTIFACT_KEY, the bot token),
# at a few GB/s: about a second for a 2 GB video.
#
#   artifact.sh seal OUT DIR FILE...   # FILEs (relative to DIR) → OUT
#   artifact.sh open IN DIR            # IN → its files in DIR
set -euo pipefail
: "${ARTIFACT_KEY:?ARTIFACT_KEY is not set}"

crypt() { openssl enc -aes-256-ctr -pbkdf2 -pass env:ARTIFACT_KEY "$@"; }

case "${1:-}" in
  seal)
    out=$2 dir=$3
    shift 3
    mkdir -p "$(dirname "$out")"
    tar -C "$dir" -cf - "$@" | crypt -out "$out"
    ;;
  open)
    mkdir -p "$3"
    crypt -d -in "$2" | tar -C "$3" -xf -
    rm -f "$2"
    ;;
  *)
    echo "usage: artifact.sh seal OUT DIR FILE... | open IN DIR" >&2
    exit 2
    ;;
esac
