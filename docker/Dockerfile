# The Media worker: the generic Marvin worker (`marvin-worker-base`, built from InnerOpen/marvin-worker) plus ffmpeg and the `mediajobs`
# kinds the Media package (docs/media.marvin-package.json) hands to a worker: media-describe (m1), media-transcribe (m2, faster-whisper on
# the CPU), media-link and media-backfill (m3). The image is tagged with the package version it goes with (m1, m2...). Build with docker/build.sh (the build context is the repository root).
#
# The chain (design §6): marvin-worker-base -> marvin-media-worker:mN -> screenplay-studio-worker:vNNN and marvin-voice-worker, which build FROM this one.
# BASE names the base image, so a check can build against a base of its own without retagging the shared `marvin-worker-base`.
ARG BASE=marvin-worker-base

# The ffmpeg stage: ffmpeg and ffprobe (and the fonts they draw with) on the generic worker, nothing else. An image that only cuts and draws
# video, such as the terminal worker, is built on this one: `docker build --target ffmpeg`, tagged marvin-media-ffmpeg by docker/build.sh.
FROM ${BASE} AS ffmpeg
USER root
# ffmpeg's package depends on Mesa's software GL stack (LLVM, Gallium, Z3: about 195 MB) for filters that draw on a GPU. Nothing here runs
# them: `ldd` on ffmpeg and ffprobe links none of the three, and the filters the renders use (subtitles, drawtext, overlay, xfade, amix,
# afade) do not load them. They go in the same layer as the install, so they never reach the image. A Debian release that renames one of
# them fails this step (dpkg --remove) instead of quietly keeping the weight.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && dpkg --remove --force-depends libllvm19 mesa-libgallium libz3-4 \
    && ffmpeg -hide_banner -version >/dev/null && ffprobe -hide_banner -version >/dev/null \
    && rm -rf /var/lib/apt/lists/*
USER 1001

# The tools stage: everything the Media kinds (and any image built on them, such as Screenplay Studio's and the local voice worker's) run
# with, and none of their code: ffmpeg and ffprobe, faster-whisper and av. They live here, once. `docker build --target tools` builds just
# this, for a purpose image that wants the tools and not the Media kinds; the image below adds the kinds to it.
FROM ffmpeg AS tools
USER root
# faster-whisper + av: media-transcribe, pinned as Screenplay Studio's image pins them (`av` because faster-whisper 1.2.1 breaks on a newer one).
# The model they read is kept in /models (HF_HOME), which the base image makes: mount a volume there (docker/compose.yml mounts transcribe-models).
RUN pip install --no-cache-dir faster-whisper==1.2.1 "av>=14,<17"
USER 1001

FROM tools AS media
USER root
COPY mediajobs ./mediajobs

ARG MEDIA_VERSION=dev
ARG MEDIA_REVISION=unknown
LABEL org.opencontainers.image.title="marvin-media-worker" org.opencontainers.image.version="${MEDIA_VERSION}"
USER 1001

# The base reads MARVIN_API_URL and MARVIN_USER_TOKEN (a token pinned to ONE workspace), and WORKER_NAME, WORKER_KINDS, WORKER_POLL_SECONDS,
# from the environment (docker/compose.yml passes them from an env file outside the repository). WORKER_IMAGE, WORKER_VERSION and
# WORKER_REVISION say which image this is, for the heartbeat Marvin's Workers page shows. HF_HOME is where the model is cached, WHISPER_MODEL
# the one media-transcribe uses unless a job names another, WHISPER_THREADS how many cores it may use (0: all).
ENV WORKER_JOB_MODULES=mediajobs.jobs \
    HF_HOME=/models WHISPER_MODEL=small WHISPER_THREADS=0 \
    MEDIA_VERSION=${MEDIA_VERSION} \
    WORKER_IMAGE=marvin-media-worker WORKER_VERSION=${MEDIA_VERSION} WORKER_REVISION=${MEDIA_REVISION}
