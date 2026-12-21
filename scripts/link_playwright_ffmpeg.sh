#!/usr/bin/env bash
# Make Playwright's video recording work where `playwright install` can't be used (e.g. a container whose
# browsers were pre-installed for another Playwright version). Linux only.
#
# The installed Python Playwright looks for ffmpeg at <browsers dir>/ffmpeg-<revision>/ffmpeg-linux. When that
# build is missing, this links the system ffmpeg there, provided it can encode VP9 (Playwright records WebM/VP9).
# An older Playwright ffmpeg build is never used in its place: its options differ and it fails at recording time.
#
# Idempotent; changes nothing when the expected build exists. On a normal machine use
# `uv run playwright install ffmpeg` instead.
set -euo pipefail

cd "$(dirname "$0")/.."

if [ "$(uname -s)" != "Linux" ]; then
  echo "Linux only; elsewhere run: uv run playwright install ffmpeg" >&2
  exit 1
fi

rev=$(uv run --quiet --extra playwright python - <<'EOF'
import json, os, playwright
path = os.path.join(os.path.dirname(playwright.__file__), "driver", "package", "browsers.json")
print(next(b["revision"] for b in json.load(open(path))["browsers"] if b["name"] == "ffmpeg"))
EOF
)
browsers="${PLAYWRIGHT_BROWSERS_PATH:-$HOME/.cache/ms-playwright}"
target="$browsers/ffmpeg-$rev/ffmpeg-linux"

if [ -e "$target" ]; then
  echo "ffmpeg build $rev already present: $target"
  exit 0
fi

system_ffmpeg=$(command -v ffmpeg || true)
if [ -z "$system_ffmpeg" ]; then
  echo "No ffmpeg build $rev in $browsers and no system ffmpeg. Install one (apt-get install -y ffmpeg) or run:" \
    "uv run playwright install ffmpeg" >&2
  exit 1
fi
encoders=$("$system_ffmpeg" -hide_banner -encoders 2>/dev/null || true)
if [[ "$encoders" != *libvpx-vp9* ]]; then
  echo "$system_ffmpeg cannot encode VP9 (libvpx-vp9), which Playwright needs to record video." >&2
  exit 1
fi

mkdir -p "$(dirname "$target")"
ln -s "$system_ffmpeg" "$target"
echo "Linked $system_ffmpeg as Playwright ffmpeg build $rev: $target"
