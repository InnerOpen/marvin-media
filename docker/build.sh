#!/usr/bin/env bash
# Build the Media worker image, tagged with the package version it goes with (docs/media.marvin-package.json: version 1 -> m1).
# The generic base is built first from ../MarvinWorker (a checkout of InnerOpen/marvin-worker next to this one), as Studio's build does;
# MEDIA_SKIP_BASE=1 uses the marvin-worker-base already on this machine instead. To try an image without touching the shared names,
# MEDIA_BASE_IMAGE=marvin-worker-base:next builds on that base and MEDIA_TAG=next tags marvin-media-worker:next only (not mN, not latest);
# either one also means no base is built from ../MarvinWorker (which would retag marvin-worker-base).
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
version="m$(python3 -c "import json,sys;print(json.load(open(sys.argv[1]))['version'])" "$here/docs/media.marvin-package.json")"
if [ "${MEDIA_SKIP_BASE:-}" != "1" ] && [ -z "${MEDIA_TAG:-}" ] && [ -z "${MEDIA_BASE_IMAGE:-}" ]; then
  docker build -q -f "$here/../MarvinWorker/docker/Dockerfile" -t marvin-worker-base "$here/../MarvinWorker" >/dev/null
fi
revision="$(git -C "$here" rev-parse --short HEAD)$(git -C "$here" diff --quiet HEAD -- . 2>/dev/null || echo -dirty)"
tags=(-t "marvin-media-worker:$version" -t marvin-media-worker:latest)
if [ -n "${MEDIA_TAG:-}" ]; then tags=(-t "marvin-media-worker:$MEDIA_TAG"); fi
shown="${MEDIA_TAG:-$version}"
docker build -f "$here/docker/Dockerfile" --build-arg BASE="${MEDIA_BASE_IMAGE:-marvin-worker-base}" --build-arg MEDIA_VERSION="$version" --build-arg MEDIA_REVISION="$revision" "${tags[@]}" "$here"
# The kinds need marvin-worker main: a create safe to try again (#15) and the metadata.worker stamp on uploads (#16). An older base fails here,
# not on the first job.
docker run --rm --entrypoint python "marvin-media-worker:$shown" -c "from marvin_worker import marvin_api as m; m.create_entry; m.working" 2>/dev/null || {
  echo "marvin-media-worker:$shown is built on a marvin-worker without create_entry or the upload stamp: check out main in ../MarvinWorker (git -C ../MarvinWorker switch main && git -C ../MarvinWorker pull) and build again" >&2
  exit 1
}
# The ffmpeg-only image (no faster-whisper, no Media kinds) that the terminal worker is built on: the same layers, so this is a tag, not a build.
ffmpeg_tags=(-t "marvin-media-ffmpeg:$version" -t marvin-media-ffmpeg:latest)
if [ -n "${MEDIA_TAG:-}" ]; then ffmpeg_tags=(-t "marvin-media-ffmpeg:$MEDIA_TAG"); fi
docker build -q -f "$here/docker/Dockerfile" --target ffmpeg --build-arg BASE="${MEDIA_BASE_IMAGE:-marvin-worker-base}" "${ffmpeg_tags[@]}" "$here" >/dev/null
echo "built marvin-media-worker:$shown at $revision$([ -n "${MEDIA_TAG:-}" ] || echo " (also :latest)"), and marvin-media-ffmpeg:$shown (ffmpeg only)"
