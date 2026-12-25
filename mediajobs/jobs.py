"""The kinds of job the Media package (docs/media.marvin-package.json) hands to a worker. Every kind is named `media-…`, so none can take the
place of another package's kind in an image that loads several (Screenplay Studio's, later).

m1: `media-describe`, a Recording entry for one audio or video file, with what the file says about itself.
m2: `media-transcribe`, what is said in a Recording's file (faster-whisper, on the CPU), on the Recording and in a Transcript's files.
m3: `media-link`, a Recording joined to the Transcript made earlier from its file; `media-backfill`, a Recording for each of a person's own
    files already in the library (a dry run first, then a batch at a time).
m4: `media-link` for an entry of another package (Studio's beat, take, sound, speech line): its file's Recording named in its `recording`
    field and the Recording's facts mirrored into the fields it has always held them in (mirror.py).

The worker runs one job at a time (marvin_worker's runner claims a job and runs it to the end in its one loop before it polls again), so a
long transcription and a describe never share the CPU inside one container: the describe waits."""

import json
import shutil
from pathlib import Path
from urllib.parse import urlencode

from marvin_worker import marvin_api
from marvin_worker.jobs import Context, JobError, job_kind

from . import audio_measure, ffmpeg, library, mirror, recording, searchable, transcribe, video, waveform

DESCRIBE = "media-describe"
TRANSCRIBE = "media-transcribe"
LINK = "media-link"
BACKFILL = "media-backfill"
TRANSCRIPT_TYPE = "transcript"
TRANSCRIPT_KIND = "transcript"  # metadata.kind on a transcript file: worker output, as Studio's transcribe marks its files


def _args(job: dict) -> dict:
    return (job.get("args") or {}) if isinstance(job.get("args"), dict) else {}


def _row(ctx: Context, slug: str) -> "dict | None":
    return next(iter(marvin_api.query(ctx.creds, {"entries": slug}, limit=1)), None)


def _data(row: dict) -> dict:
    return dict(row.get("dataJson") or row.get("data") or {})


def recordings_of(ctx: Context, asset_id: str) -> list[dict]:
    """The Recordings of one asset, oldest first (the Trash left out). One is expected; a second can only come from a race or a hand-made one."""
    spec = {"entry_type": recording.ENTRY_TYPE, "data": {"asset": asset_id}, "sort": {"by": "created_at", "direction": "asc"}}
    return marvin_api.query(ctx.creds, spec, limit=20)


def _type_id(ctx: Context, slug: str) -> str:
    types = {t["slug"]: t["id"] for t in json.loads(marvin_api.request(ctx.creds, "/api/platform/entry-types"))}
    if slug not in types:
        raise JobError(f"this workspace has no “{slug}” entry type: install the Media package (docs/media.marvin-package.json) first")
    return str(types[slug])


def find_or_create(ctx: Context, asset: dict, kind: str) -> tuple[dict, bool]:
    """(the asset's Recording, whether this job made it). Found by its `asset` field first, so a Recording made by hand (with a slug of its own)
    counts. Otherwise made under the fixed slug with ONLY {asset, kind, status: new}: the facts follow in a second write, so a workflow that
    listens for a Recording becoming `described` hears every one, a new one too.

    Marvin gives a create whose slug is taken the next free one (`rec-…-2`) instead of refusing it. So when the slug comes back changed, the
    Recordings of the asset are read again: if another job made one meanwhile (the oldest), this job's is moved to the Trash and that one is
    used. If this job's is the only one (the slug is held by a Recording in the Trash), it is kept as it is."""
    asset_id = str(asset["id"])
    found = recordings_of(ctx, asset_id)
    if found:
        return found[0], False
    slug = recording.slug_for(asset_id)
    title = str(asset.get("name") or asset.get("slug") or slug)
    made = marvin_api.create_entry(ctx.creds, _type_id(ctx, recording.ENTRY_TYPE), slug, title, {"asset": asset_id, "kind": kind, "status": "new"})
    if made.get("slug") == slug:
        return made, True
    first = next(iter(recordings_of(ctx, asset_id)), None)
    if first is not None and first.get("id") != made.get("id"):
        marvin_api.request(ctx.creds, f"/api/platform/entries/{made['id']}", method="DELETE")
        ctx.note(f"another job made {first.get('slug')} for this file at the same moment: that one is used, the copy ({made.get('slug')}) is in the Trash")
        return first, False
    ctx.note(f"{slug} is taken (by a Recording in the Trash): this one is {made.get('slug')}")
    return made, True


def write_entry(ctx: Context, slug: str, put: dict) -> bool:
    """Merge `put` into the entry's fields as they are NOW (read just before), and write only when something changes: an unchanged write
    would still be an `entry_updated` for every workflow to weigh. True when it wrote."""
    row = _row(ctx, slug)
    if row is None:
        raise JobError(f"the Recording “{slug}” is gone (moved to the Trash while the file was being described?)")
    before = _data(row)
    after = {**before, **put}
    if after == before:
        return False
    body = json.dumps({"title": row.get("title"), "slug": row.get("slug"), "dataJson": after}).encode()
    marvin_api.request(ctx.creds, f"/api/platform/entries/{row['id']}", method="PATCH", data=body, content_type="application/json")
    return True


def write_asset_facts(ctx: Context, asset: dict, key: str, facts: dict) -> bool:
    """The facts on the file's own metadata too, under `video` or `audio`, exactly as Studio's describe-video writes them (v226, v229), the other
    keys kept. Written only when they change. One that cannot be written is said, not fatal: the Recording has them."""
    meta = dict(asset.get("metadataJson") or {})
    if meta.get(key) == facts:
        return False
    try:
        body = json.dumps({"metadata": {**meta, key: facts}}).encode()
        marvin_api.request(ctx.creds, f"/api/platform/assets/{asset['id']}", method="PATCH", data=body, content_type="application/json")
    except marvin_api.MarvinError as e:
        ctx.note(f"could not write the facts to the file's own metadata ({str(e).splitlines()[0][:120]}); the Recording has them")
        return False
    return True


def write_speech(ctx: Context, asset: dict, timestamped: str, *, kind: str, job_slug: str, transcript: str = "", refresh: bool = True) -> tuple[str, str]:
    """What is said in the file, as its `description` (searchable.py: the header, then `[h:mm:ss] text` lines, cut at a line under
    searchable.MAX_CHARS), so Marvin's AI index finds it. `asset` is the file as read JUST before (its metadata is sent back whole, with
    `description_by` added: Marvin replaces an asset's metadata on a write). Written when the description is empty, or (with `refresh`) when
    this worker wrote it and nobody has changed it since; a description a person wrote or edited is never touched. Nothing is written when
    nothing would change. (outcome, what to say): outcome is written, refreshed, unchanged, kept, in-trash or failed."""
    name = str(asset.get("name") or asset.get("slug") or asset.get("id"))
    if asset.get("trashedAt"):
        return "in-trash", f"{name} is in the Trash: its description is left as it is"
    whose = searchable.owner(asset)
    if whose == "person":
        return "kept", f"{name} has a description a person wrote: left as it is (the speech is on its Recording and Transcript)"
    if whose == "worker" and not refresh:
        return "unchanged", f"{name}'s description holds its speech already (written by {(asset.get('metadataJson') or {})[searchable.MARK].get('kind')})"
    description, cut = searchable.compose(name, timestamped, transcript=transcript)
    if whose == "worker" and str(asset.get("description") or "").strip() == description.strip():
        return "unchanged", f"{name}'s description holds this speech already: unchanged"
    meta = dict(asset.get("metadataJson") or {})
    body = json.dumps({"description": description, "metadata": {**meta, searchable.MARK: searchable.mark(kind, job_slug, description)}}).encode()
    try:
        marvin_api.request(ctx.creds, f"/api/platform/assets/{asset['id']}", method="PATCH", data=body, content_type="application/json")
    except marvin_api.MarvinUnreachable:
        raise
    except marvin_api.MarvinError as e:
        return "failed", f"the speech could not be written to {name}'s description ({str(e).splitlines()[0][:120]})"
    again = whose == "worker"
    said = f"the speech written{' again' if again else ''} to {name}'s description ({len(description)} characters" + (f", cut at {searchable.MAX_CHARS}" if cut else "") + "), so search finds it"
    return ("refreshed" if again else "written"), said


def _find_asset(ctx: Context, ref: str) -> "dict | None":
    try:
        found = marvin_api.asset(ctx.creds, ref)
    except marvin_api.MarvinError:
        return None
    return None if found.get("trashedAt") else found


def _slug_clash(e: Exception) -> bool:
    """Marvin refused an upload because its slug is taken (an asset's slug is unique in the workspace, one in the Trash included)."""
    said = str(e).lower()
    return any(word in said for word in ("constraint", "taken", "already"))


def _upload_free(ctx: Context, file: Path, slug: str, **fields) -> dict:
    """Upload under `slug`, or under the first of `slug-2`, `slug-3`... that is free: a slug a file made earlier holds (a job tried again, a
    poster asked for again) is not an error. Any other refusal is raised as it is."""
    clash: "Exception | None" = None
    for n in range(1, 10):
        try:
            return marvin_api.upload_asset(ctx.creds, file, slug=slug if n == 1 else f"{slug}-{n}", **fields)
        except marvin_api.MarvinError as e:
            if not _slug_clash(e):
                raise
            clash = e
    raise marvin_api.MarvinError(f"no free slug after {slug}: {clash}")


def _ours(poster: "dict | None", asset_id: str) -> bool:
    meta = (poster or {}).get("metadataJson") or {}
    return meta.get("kind") == recording.POSTER_KIND and meta.get("video") == asset_id


def make_poster(ctx: Context, src: Path, total: float, rec_slug: str, asset_id: str, name: str, job_slug: str, *, force: bool) -> "str | None":
    """The video's poster frame as an image asset: its id, or None (said) when no frame could be pictured. The poster has a fixed slug, so a
    job tried again finds the one it uploaded (unless `force`, which makes a new one). It says what made it: `metadata.worker` and `kind`
    (worker output, never a person's upload) and `derived_from` the video (Marvin files it as a version of the video)."""
    slug = recording.poster_slug(rec_slug)  # with `force` it is taken, so the new one gets the next free slug (`-2`)
    if not force and _ours(had := _find_asset(ctx, slug), asset_id):
        return str(had["id"])
    out = ctx.work / f"{slug}.jpg"
    at = round(video.poster_at(total), 3)
    try:
        video.poster(src, total, out)
        made = _upload_free(
            ctx, out, slug, name=f"Poster: {name}", mime="image/jpeg", description=f"A frame of {name}, about {at:g} s in.",
            metadata={"kind": recording.POSTER_KIND, "recording": rec_slug, "video": asset_id, "at": at, "derived_from": asset_id, "worker": {"kind": DESCRIBE, "job": job_slug}},
        )  # fmt: skip
    except (ffmpeg.FfmpegError, marvin_api.MarvinError) as e:
        ctx.note(f"no poster: {str(e).splitlines()[0][:200]}")
        return None
    return str(made["id"])


def _trash_old_poster(ctx: Context, ref, keep: str, asset_id: str) -> None:
    """A poster this package made for this file and no longer used goes to the Trash; anything else in the field is left alone."""
    if not ref or not isinstance(ref, str) or ref == keep:
        return
    try:
        if _ours(_find_asset(ctx, ref), asset_id):
            marvin_api.request(ctx.creds, f"/api/platform/assets/{ref}", method="DELETE")
    except marvin_api.MarvinError as e:
        ctx.note(f"the old poster {ref} was left in the library ({str(e).splitlines()[0][:120]})")


def listen(ctx: Context, src: Path, seconds: float) -> dict:
    """What is heard in the file, measured as Studio's describe-audio, measure-level and make-waveform measure it. A measure that fails is said
    and left out: the file's length and make are known already."""
    try:
        edges = audio_measure.silence_edges(src, seconds)
        heard = audio_measure.loudness(src)
        levels = audio_measure.levels(src)
        stats = audio_measure.stats(src)
    except ffmpeg.FfmpegError as e:
        ctx.note(f"could not measure the sound: {str(e).splitlines()[0][:200]}")
        return {}
    try:
        wave = waveform.peaks(src)
    except ffmpeg.FfmpegError as e:
        ctx.note(f"no waveform: {str(e).splitlines()[0][:200]}")
        wave = None
    return recording.heard_facts(seconds=seconds, edges=edges, loudness=heard, levels=levels, stats=stats, wave=wave)


@job_kind(
    DESCRIBE,
    description="Make (or find) the Recording entry of an audio or video file and write what the file says about itself: its length, its make (codec, sample rate, channels), for a video its picture's size as a player shows it, frame rate, whether it has sound and a poster frame; for anything with sound how loud it is (LUFS, average, peak, noise floor, clipped), the silence before and after, and its waveform. The same facts go on the file's own metadata (`video` or `audio`). Nothing is changed in the file. A Recording already described is left as it is unless `force`",
    inputs={
        "asset": {"type": "asset", "required": False, "accepts": ["audio/*", "video/*"], "description": "the audio or video file (its slug or id)"},
        "recording": {"type": "string", "required": False, "description": "or the Recording entry's slug: its file is described again"},
        "force": {"type": "boolean", "required": False, "description": "describe it again even when it was described (and make a new poster)"},
    },
    produces=["image/jpeg"],
    needs=["ffmpeg"],
)
def media_describe(job: dict, ctx: Context) -> dict:
    """An audio or video file → its Recording (found or made) with the file's facts, and the same facts on the file's own metadata."""
    args = _args(job)
    ref, rec_ref, force = str(args.get("asset") or "").strip(), str(args.get("recording") or "").strip(), args.get("force") is True
    if rec_ref:
        rec_row = _row(ctx, rec_ref)
        if rec_row is None:
            raise JobError(f"no Recording “{rec_ref}”")
        held = str(_data(rec_row).get("asset") or "").strip()
        if not held:
            raise JobError(f"the Recording “{rec_ref}” has no file in its asset field")
        if ref and ref != held:
            raise JobError(f"the Recording “{rec_ref}” is of another file than “{ref}”: give one or the other")
        ref = held
    if not ref:
        raise JobError("media-describe needs args.asset (the file's slug or id) or args.recording (a Recording's slug)")
    try:
        asset = marvin_api.asset(ctx.creds, ref)
    except marvin_api.MarvinError as e:
        raise JobError(f"no file “{ref}” ({str(e).splitlines()[0][:160]})") from e
    asset_id, mime = str(asset["id"]), str(asset.get("mimeType") or "")
    name = str(asset.get("name") or asset.get("slug") or ref)
    if asset.get("trashedAt"):
        raise JobError(f"“{name}” is in the Trash")
    if not (recording.is_video(mime, name) or recording.is_audio(mime, name)):
        raise JobError(f"“{name}” ({mime or 'unknown type'}) is not a recording: media-describe takes an audio or video file")
    job_slug = str(job.get("job") or ctx.name or "")

    rec, made = find_or_create(ctx, asset, recording.kind_guess(mime, name))
    rec_slug, before = str(rec["slug"]), _data(rec)
    if not force and not made and recording.is_done(before, asset.get("metadataJson") or {}):
        said = f"{rec_slug} was described already ({before.get('duration_seconds'):g} s): left as it is. Ask with force to describe it again."
        return {"result": {"recording": rec_slug, "asset": asset_id, "skipped": True, "summary": said}, "log": said}

    src = ctx.work / f"recording{Path(str(asset.get('originalFilename') or name)).suffix or '.bin'}"
    marvin_api.download_asset(ctx.creds, asset_id, src)
    try:
        streams = [] if mime.startswith("audio/") else ffmpeg.probe_video(src).get("streams") or []
        key = recording.kind_of(mime, streams)
        described = video.describe(src) if key == "video" else audio_measure.describe(src)
        make = recording.sound_make(audio_measure.probe_audio(src)) if key == "video" and described["has_audio"] else {}
    except (ffmpeg.FfmpegError, ValueError) as e:
        if before.get("status") in (None, "", "new", "failed"):
            write_entry(ctx, rec_slug, {"status": "failed", "job": job_slug} if job_slug else {"status": "failed"})
        raise JobError(f"could not read “{name}” as a recording: {str(e).splitlines()[0][:200]}") from e
    total = float(described["duration_seconds"])
    ctx.note(f"{name}: {key}, {total:g} s" + (f", {described['width']}x{described['height']}" if key == "video" else ""))
    heard = listen(ctx, src, total) if key == "audio" or described["has_audio"] else {}
    wrote_meta = write_asset_facts(ctx, asset, key, described)

    put = recording.fields(key, described, make, heard)
    if key == "video":
        poster = make_poster(ctx, src, total, rec_slug, asset_id, name, job_slug, force=force)
        if poster:
            put["poster"] = poster
    if not str(before.get("source") or "").strip():  # a Recording that says where it came from is believed (a person may have corrected it)
        put["source"] = recording.source_of(asset)
    put["status"] = recording.next_status(before.get("status"))
    if job_slug:
        put["job"] = job_slug
    wrote = write_entry(ctx, rec_slug, put)
    if put.get("poster"):  # a new poster took the old one's place (a poster that failed leaves the old one where it is)
        _trash_old_poster(ctx, before.get("poster"), put["poster"], asset_id)

    facts = {k: v for k, v in put.items() if k not in ("waveform", "job")}
    said = f"{name}: {total:g} s of {key}" + (f", {described['width']}x{described['height']}" if key == "video" else "")
    said += (f", {heard['level_lufs']:g} LUFS" if "level_lufs" in heard else "") + (", no sound" if key == "video" and not described["has_audio"] else "")
    said += f"; {'made' if made else 'found'} {rec_slug}" + (", written" if wrote else ", unchanged") + ("; the file's metadata updated" if wrote_meta else "")
    return {"result": {"recording": rec_slug, "asset": asset_id, "created": made, **facts}, "log": said}


# ── media-transcribe ────────────────────────────────────────────────────────
FILE_MIME = {"text": "text/plain", "timestamped": "text/plain", "paragraphs": "text/plain", "json": "application/json"}
FILE_LABEL = {"text": "transcript", "timestamped": "transcript with times", "paragraphs": "transcript in paragraphs", "json": "transcript (JSON)"}
TRANSCRIPT_FIELD = {"text": "words", "timestamped": "timestamped", "paragraphs": "paragraphs", "json": "json"}  # file -> the Transcript's field


def transcript_slug(rec_slug: str) -> str:
    """The Transcript's slug: fixed, so a job tried again (or a second one) finds the Transcript it made instead of making another."""
    return f"{rec_slug}-transcript"


def described_recording(ctx: Context, args: dict, job_slug: str) -> dict:
    """The Recording to transcribe, described: found by its slug (`recording`) or its file (`asset`), and made and described first, with
    media-describe's own logic, when it is missing or not described yet. Describing writes `described`, which is what the workflow
    media-transcribe-on-describe listens for: with it on, that queues a second transcribe job, which finds this one's work done and skips."""
    ref, rec_ref = str(args.get("asset") or "").strip(), str(args.get("recording") or "").strip()
    row = None
    if rec_ref:
        row = _row(ctx, rec_ref)
        if row is None:
            raise JobError(f"no Recording “{rec_ref}”")
        held = str(_data(row).get("asset") or "").strip()
        if ref and held and ref != held:
            raise JobError(f"the Recording “{rec_ref}” is of another file than “{ref}”: give one or the other")
    elif ref:
        try:
            found = marvin_api.asset(ctx.creds, ref)
        except marvin_api.MarvinError as e:
            raise JobError(f"no file “{ref}” ({str(e).splitlines()[0][:160]})") from e
        row = next(iter(recordings_of(ctx, str(found["id"]))), None)
    else:
        raise JobError("media-transcribe needs args.asset (the file's slug or id) or args.recording (a Recording's slug)")
    if row is not None and _data(row).get("status") not in (None, "", "new", "failed"):
        return row
    ctx.note("not described yet: describing it first")
    said = media_describe({"job": job_slug, "kind": DESCRIBE, "args": {"recording": row["slug"]} if row else {"asset": ref}}, ctx)
    return _row(ctx, said["result"]["recording"]) or {}


def _upload_files(ctx: Context, files: dict, *, asset_id: str, rec_slug: str, title: str, files_slug: str, language: str, seconds: float) -> dict:
    """The transcript's files as assets, each saying what it is (`kind: transcript`), which file it was heard from (`derived_from`, so Marvin
    files it as a version of the recording, and `source`) and which Recording; the worker adds `metadata.worker` itself. {file: asset id}.
    Each slug is `<files_slug>-<file>`: the job's own slug for a transcribe job, one per Recording when a backfill hears several (an asset's
    slug is unique in the workspace, so two files under one slug would refuse the second)."""
    out = {}
    for key, path in files.items():
        slug = f"{files_slug or rec_slug}-{key}"
        had = _find_asset(ctx, slug)  # a job tried again finds the file its first try uploaded (a Recording's own, not another file's)
        meta = (had or {}).get("metadataJson") or {}
        if meta.get("kind") == TRANSCRIPT_KIND and meta.get("source") == asset_id:
            out[key] = str(had["id"])
            continue
        made = _upload_free(
            ctx, path, slug, name=f"{FILE_LABEL[key][:1].upper()}{FILE_LABEL[key][1:]}: {title}", mime=FILE_MIME[key],
            description=f"Speech in {title}, as text (faster-whisper).",
            metadata={"kind": TRANSCRIPT_KIND, "source": asset_id, "derived_from": asset_id, "recording": rec_slug, "language": language, "seconds": seconds},
        )  # fmt: skip
        out[key] = str(made["id"])
    return out


def _transcript_of(ctx: Context, rec: dict) -> "dict | None":
    """The Recording's Transcript: the one its `transcript` field names, else the oldest that names the Recording back."""
    named = str(_data(rec).get("transcript") or "").strip()
    if named and (row := _row(ctx, named)) is not None:
        return row
    spec = {"entry_type": TRANSCRIPT_TYPE, "data": {"recording": rec["slug"]}, "sort": {"by": "created_at", "direction": "asc"}}
    return next(iter(marvin_api.query(ctx.creds, spec, limit=5)), None)


def _trash_old_files(ctx: Context, before: dict, keep: set[str], asset_id: str) -> None:
    """Files a transcription of THIS recording made and a new one replaced go to the Trash; anything else in the fields is left alone."""
    for key in TRANSCRIPT_FIELD.values():
        ref = before.get(key)
        if not ref or not isinstance(ref, str) or ref in keep:
            continue
        old = _find_asset(ctx, ref)
        meta = (old or {}).get("metadataJson") or {}
        if meta.get("kind") == TRANSCRIPT_KIND and meta.get("derived_from") == asset_id:
            try:
                marvin_api.request(ctx.creds, f"/api/platform/assets/{ref}", method="DELETE")
            except marvin_api.MarvinError as e:
                ctx.note(f"the old transcript file {ref} was left in the library ({str(e).splitlines()[0][:120]})")


def keep_transcript(ctx: Context, rec: dict, fields: dict, title: str) -> str:
    """Find or make the Recording's Transcript and write the files and facts to it (its notes kept). Its slug."""
    row = _transcript_of(ctx, rec)
    if row is None:
        slug = transcript_slug(rec["slug"])
        row = marvin_api.create_entry(ctx.creds, _type_id(ctx, TRANSCRIPT_TYPE), slug, f"Transcript: {title}", fields)
        return str(row["slug"])
    before = _data(row)
    write_entry(ctx, str(row["slug"]), fields)
    _trash_old_files(ctx, before, {str(v) for v in fields.values()}, str(fields["source"]))
    return str(row["slug"])


@job_kind(
    TRANSCRIBE,
    description="Hear what is said in a Recording's audio or video file with faster-whisper, on this machine's CPU (free), and write it to the Recording: the language, the words as text, and each word with its start and end in seconds from the file's start ([{text, start, end}]); status transcribed, or no-speech when nothing is said. The words, the words with times, in paragraphs and as JSON are kept as files on the Recording's Transcript entry (made or found). A Recording not described yet is described first. Only recordings of 1 to 1800 seconds; a generated one (a made voice) or one heard already is left alone unless `force`. Speech heard is also written into the file's description, as a line naming the file and then the words with times ([h:mm:ss] text, a line each), so Marvin's AI search finds what was said and where: only when the description is empty or this worker wrote it (metadata.description_by, kept with the file's other metadata); a description a person wrote is never replaced. No speech leaves the description alone. The file itself is never changed. With `entry` (and `field`, `mirror`, `ref_field`, as media-link takes them), that entry's mirrored facts are written again afterwards",
    inputs={
        "asset": {"type": "asset", "required": False, "accepts": ["audio/*", "video/*"], "description": "the audio or video file (its slug or id)"},
        "recording": {"type": "string", "required": False, "description": "or the Recording entry's slug"},
        "language": {"type": "string", "required": False, "description": "the spoken language as a code, e.g. en; empty to detect it"},
        "hotwords": {"type": "string", "required": False, "description": "names and unusual words to listen for, so they are spelled right"},
        "model": {"type": "string", "required": False, "description": "tiny, base, small, medium or large-v3 (default small)"},
        "force": {"type": "boolean", "required": False, "description": "transcribe it even when it was heard already, or a service made it"},
        "entry": {"type": "string", "required": False, "description": "an entry using the file (as media-link names it): its mirrored facts are written again once the words are known, heard now or before"},
        "field": {"type": "string", "required": False, "description": "with entry: its field holding the file"},
        "ref_field": {"type": "string", "required": False, "description": "with entry: its field naming the Recording (recording by default)"},
    },
    produces=["text/plain", "application/json"],
    needs=["python:faster_whisper"],
)
def media_transcribe(job: dict, ctx: Context) -> dict:
    """A Recording's file → what is said in it, on the Recording (language, text, words, status) and as files on its Transcript; with an
    entry (queued by media-link), that entry's mirror written again, so a beat's clip_text and clip_words follow the words."""
    job_slug, args = str(job.get("job") or ctx.name or ""), _args(job)
    out = transcribe_recording(ctx, args, job_slug, files_slug=job_slug)
    slug = str(args.get("entry") or "").strip()
    rec = _row(ctx, str(out["result"].get("recording") or "")) if slug and out["result"].get("recording") else None
    if rec is None:
        return out
    row = _row(ctx, slug)
    if row is None:
        ctx.note(f"no entry “{slug}” to copy the words to")
        return out
    name, field, ref_field = _entry_args(ctx, args, row)
    done = mirror_entry(ctx, slug, field, name, ref_field, str(_data(rec).get("asset") or ""), rec)
    said = f"{slug}: " + (done["summary"] if done.get("skipped") else (", ".join(done["wrote"]) + " written") if done["wrote"] else "nothing to change")
    return {"result": {**out["result"], "entry": done}, "log": f"{out['log']}; {said}"}


def transcribe_recording(ctx: Context, args: dict, job_slug: str, *, files_slug: str, kind: str = TRANSCRIBE) -> dict:
    """media-transcribe's work, for its own job or for a backfill that hears several Recordings in one job (`files_slug` names the files,
    `kind` is the job's, for the description's `description_by`). Speech heard is also written to the file's description (write_speech)."""
    force = args.get("force") is True
    rec = described_recording(ctx, args, job_slug)
    rec_slug, data = str(rec.get("slug") or ""), _data(rec)

    def answer(put: dict, said: str, **result) -> dict:
        if put and job_slug:
            put["job"] = job_slug
        if put:
            write_entry(ctx, rec_slug, put)
        return {"result": {"recording": rec_slug, "asset": data.get("asset"), **result, "summary": said}, "log": said}

    if why := transcribe.refusal(data, force=force):
        return answer({}, f"{rec_slug} was not transcribed: {why}.", skipped=True)
    asset_id = str(data.get("asset") or "")
    if data.get("has_audio") is False:
        return answer({"status": "no-speech", "text": "", "words": []}, f"{rec_slug} has no sound: nothing to hear", words=0)
    try:
        asset = marvin_api.asset(ctx.creds, asset_id)
    except marvin_api.MarvinError as e:
        raise JobError(f"the file of {rec_slug} cannot be read ({str(e).splitlines()[0][:160]})") from e
    title = str(asset.get("name") or asset.get("slug") or asset_id)
    src = ctx.work / f"recording{Path(str(asset.get('originalFilename') or title)).suffix or '.bin'}"
    marvin_api.download_asset(ctx.creds, asset_id, src)
    if not transcribe.has_sound(src):
        return answer({"status": "no-speech", "text": "", "words": []}, f"{title} has no sound stream: nothing to hear", words=0)

    model = transcribe.load_model(str(args.get("model") or transcribe.MODEL))
    language, hotwords = str(args.get("language") or "").strip() or None, str(args.get("hotwords") or "").strip() or None
    made = transcribe.transcribe_file(model, src, ctx.work / (job_slug or "transcript"), language=language, hotwords=hotwords, note=ctx.note)
    if not made["files"]:
        return answer({"status": "no-speech", "text": "", "words": []}, f"no speech heard in {title}", words=0, seconds=made["seconds"])

    files = _upload_files(ctx, made["files"], asset_id=asset_id, rec_slug=rec_slug, title=title, files_slug=files_slug, language=made["language"], seconds=made["seconds"])
    fields = {TRANSCRIPT_FIELD[k]: v for k, v in files.items()}
    fields.update(source=asset_id, recording=rec_slug, language=made["language"], duration_seconds=data.get("duration_seconds", made["seconds"]))
    if job_slug:
        fields["job"] = job_slug
    kept = keep_transcript(ctx, rec, fields, title)
    words = transcribe.on_recording(made["words"])
    said = f"{len(made['words'])} words heard in {title} ({made['language']}), {made['segments']} segments; written to {rec_slug} and {kept}"
    if made["words"] and not words:
        said += f" (over {transcribe.WORDS_ON_RECORDING} words: the word times are in the Transcript's JSON file only)"
    put = {"language": made["language"], "text": made["text"], "words": words, "status": "transcribed", "transcript": kept}
    out = answer(put, said, language=made["language"], seconds=made["seconds"], segments=made["segments"], words=len(made["words"]), transcript=kept, files=files)
    described, told = _speech_to_file(ctx, asset_id, made["files"]["timestamped"].read_text(encoding="utf-8"), kind=kind, job_slug=job_slug, transcript=kept)
    out["result"].update(description=described, summary=f"{said}; {told}")
    out["log"] = out["result"]["summary"]
    return out


def _speech_to_file(ctx: Context, asset_id: str, timestamped: str, **how) -> tuple[str, str]:
    """write_speech for a transcription that just ended, after the Recording is written (the description is the extra, never what costs the
    transcription): the file read again first (the model ran for minutes since it was read), and what happened said in the job's log. Any
    failure, Marvin out of reach too, is said and the job ends done: the Recording and its Transcript hold the words."""
    try:
        outcome, said = write_speech(ctx, marvin_api.asset(ctx.creds, asset_id), timestamped, **how)
    except marvin_api.MarvinError as e:
        outcome, said = "failed", f"the speech could not be written to the file's description ({str(e).splitlines()[0][:120]})"
    ctx.note(said)
    return outcome, said


# ── media-link ──────────────────────────────────────────────────────────────
def _transcripts_of_file(ctx: Context, asset_id: str) -> list[dict]:
    """The Transcripts heard from one file (their `source`), oldest first, the Trash left out: Studio's older ones too, which name the file
    but no Recording (`transcript-recording-nov-18-2026-54618-pm`)."""
    spec = {"entry_type": TRANSCRIPT_TYPE, "data": {"source": asset_id}, "sort": {"by": "created_at", "direction": "asc"}}
    return marvin_api.query(ctx.creds, spec, limit=50)


def link_recording(ctx: Context, rec: dict) -> dict:
    """Join a Recording and the Transcripts made from its file, writing only what differs: the Recording's `transcript` names one (the one it
    names already while that one is live, else the oldest that names this Recording back, else the oldest heard from the file and naming no
    Recording), and every Transcript of the file that names no Recording gets this one. A Transcript that names ANOTHER Recording is left as
    it is and said (a Recording made by hand next to the worker's). {recording, transcript, transcripts, wrote}."""
    rec_slug, data = str(rec["slug"]), _data(rec)
    asset_id = str(data.get("asset") or "")
    if not asset_id:
        raise JobError(f"the Recording “{rec_slug}” has no file in its asset field")
    heard = _transcripts_of_file(ctx, asset_id)
    named = str(data.get("transcript") or "").strip()
    chosen = _row(ctx, named) if named else None
    if named and chosen is None:
        ctx.note(f"{rec_slug} names the Transcript {named}, which is gone (in the Trash?): another is looked for")
    if chosen is None:
        free = [t for t in heard if str(_data(t).get("recording") or "") in ("", rec_slug)]
        chosen = next((t for t in free if _data(t).get("recording") == rec_slug), None) or next(iter(free), None)
    wrote: list[str] = []
    if chosen is not None and named != chosen["slug"] and write_entry(ctx, rec_slug, {"transcript": str(chosen["slug"])}):
        wrote.append(f"{rec_slug}.transcript")
    for row in heard + ([chosen] if chosen is not None and chosen["slug"] not in {t["slug"] for t in heard} else []):
        held = str(_data(row).get("recording") or "").strip()
        if not held:
            if write_entry(ctx, str(row["slug"]), {"recording": rec_slug}):
                wrote.append(f"{row['slug']}.recording")
        elif held != rec_slug:
            ctx.note(f"the Transcript {row['slug']} names another Recording ({held}): left as it is")
    return {"recording": rec_slug, "asset": asset_id, "transcript": str(chosen["slug"]) if chosen is not None else None, "transcripts": [str(t["slug"]) for t in heard], "wrote": wrote}


MIRROR_OFF = ("false", "no", "n", "0", "off", "none")
MIRROR_ON = ("", "true", "yes", "y", "1", "on")


def entry_types(ctx: Context) -> dict[str, dict]:
    """The workspace's entry types by id: {slug, fields}."""
    rows = json.loads(marvin_api.request(ctx.creds, "/api/platform/entry-types"))
    return {str(t["id"]): {"slug": t["slug"], "fields": ((t.get("schemaJson") or t.get("schema_json") or {}).get("fields") or [])} for t in rows}


def type_of(types: dict[str, dict], row: dict) -> dict:
    """An entry's type ({slug, fields}) from its `entryTypeId`."""
    return types.get(str(row.get("entryTypeId") or ""), {"slug": str(row.get("entryType") or ""), "fields": []})


def mirror_name(value, entry_type: str) -> "str | None":
    """The mirror map an argument asks for: a map's name; yes (or nothing: the default) for the map of the entry's type (none for a type with
    no map); no or `none` for no mirror at all, only the entry's `recording` (design P15)."""
    text = "true" if value is None or value is True else "false" if value is False else str(value).strip().lower()
    if text in MIRROR_OFF:
        return None
    if text in mirror.MAPS:
        return text
    if text in MIRROR_ON:
        return mirror.BY_TYPE.get(entry_type)
    raise JobError(f"mirror “{value}” is not one of {', '.join(mirror.MAPS)} (or yes, or no)")


def _studio_poster(ctx: Context, ref, slug: str) -> None:
    """A poster Studio's describe-video made for this beat (v226: `kind: clip-poster`, `beat: <slug>`) goes to the Trash once the beat no longer
    shows it, as describe-video sends it there. A Recording's own poster is never touched: the Recording keeps it, and other entries may show it."""
    if not ref or not isinstance(ref, str):
        return
    meta = (_find_asset(ctx, ref) or {}).get("metadataJson") or {}
    if meta.get("kind") == "clip-poster" and meta.get("beat") == slug:
        try:
            marvin_api.request(ctx.creds, f"/api/platform/assets/{ref}", method="DELETE")
        except marvin_api.MarvinError as e:
            ctx.note(f"the old poster {ref} was left in the library ({str(e).splitlines()[0][:120]})")


def mirror_entry(ctx: Context, slug: str, field: str, name: "str | None", ref_field: str, held: str, rec: "dict | None") -> dict:
    """Write an entry's `ref_field` and its mirrored facts from `rec`, the Recording of the file `held` (or empty them all when `held` is
    empty), reading the entry just before and writing only what differs. Nothing is written when the entry's field no longer holds `held`
    (a newer job has the newer file), nor from a Recording of another file (the trust rule). {entry, wrote, left_out, skipped?}."""
    row = _row(ctx, slug)
    if row is None:
        raise JobError(f"no entry “{slug}”")
    before = _data(row)
    now = str(before.get(field) or "").strip()
    if now != held:
        said = f"{slug}'s {field} changed since this was asked for: nothing written (the job asked for since links the new file)"
        return {"entry": slug, "wrote": [], "skipped": True, "summary": said}
    if why := mirror.held_back(before):
        said = f"{slug} is waiting on a workflow ({why}): nothing written, so that workflow is not set off again; it is linked again when it leaves the queue"
        return {"entry": slug, "wrote": [], "skipped": True, "summary": said}
    if not held:
        after, left_out = mirror.cleared(before, name, ref_field), []
    else:
        rec_data = _data(rec or {})
        if not mirror.trusted(rec_data, held):
            said = f"{(rec or {}).get('slug')} is not of the file in {slug}'s {field}: nothing written"
            return {"entry": slug, "wrote": [], "skipped": True, "summary": said}
        full = mirror.MAPS[name](rec_data, before) if name else {}
        facts, left_out = mirror.within_limits(full, type_of(entry_types(ctx), row)["fields"]) if full else (full, [])
        if left_out:
            ctx.note(f"left as they are on {slug}, outside what the field allows: " + ", ".join(f"{k} ({full[k]})" for k in left_out))
        stale = bool(str(before.get(ref_field) or "").strip()) and before.get(ref_field) != rec["slug"]
        after = mirror.merged(before, facts, {ref_field: str(rec["slug"])}, stale=stale)
    wrote = mirror.changed(before, after)
    if wrote:
        body = json.dumps({"title": row.get("title"), "slug": row.get("slug"), "dataJson": after}).encode()
        marvin_api.request(ctx.creds, f"/api/platform/entries/{row['id']}", method="PATCH", data=body, content_type="application/json")
        if "clip_poster" in wrote:
            _studio_poster(ctx, before.get("clip_poster"), slug)
    return {"entry": slug, "wrote": wrote, "left_out": left_out}


def _queue_hearing(ctx: Context, job_slug: str, rec: dict, entry: dict, title: str) -> dict:
    """Queue media-transcribe for the Recording, with the entry to mirror again once its words are heard (they reach the beat then). Never fails
    the link: a queue that cannot be reached is said."""
    data = _data(rec)
    if data.get("status") in recording.HEARD:
        return {"words": f"{rec['slug']} was heard already"}
    if data.get("has_audio") is not True:
        return {"words": f"{rec['slug']} has no sound: nothing to hear"}
    if data.get("source") == "generated":
        return {"words": f"{rec['slug']} was made by a service, which said its words: not transcribed"}
    try:
        made = marvin_api.create_entry(
            ctx.creds, _type_id(ctx, "job"), f"{job_slug or rec['slug']}-hear", f"Hear: {title}"[:200],
            {"kind": TRANSCRIBE, "args": {"recording": str(rec["slug"]), **entry}, "status": "queued"},
        )  # fmt: skip
    except (JobError, marvin_api.MarvinError) as e:
        return {"words": f"could not ask for the words ({str(e).splitlines()[0][:160]})"}
    return {"words": f"the words are being heard ({made.get('slug')})", "transcribe_job": made.get("slug")}


def _entry_args(ctx: Context, args: dict, row: dict) -> tuple["str | None", str, str]:
    """(the mirror map, the field holding the file, the field naming the Recording) for an entry: as the job names them, else by its type
    (a beat's clip, any other's audio), the field whether the mirror is on or off."""
    entry_type = type_of(entry_types(ctx), row)["slug"]
    name = mirror_name(args.get("mirror"), entry_type)
    field = str(args.get("field") or "").strip() or mirror.field_of(name or mirror.BY_TYPE.get(entry_type))
    return name, field, str(args.get("ref_field") or "").strip() or mirror.REF_FIELD


def link_entry(ctx: Context, args: dict, job_slug: str) -> dict:
    """media-link for an entry of another package (Studio's beat, take, sound or speech line): the Recording of the file in its `field`, found or
    made and described, named in its `ref_field`, with the facts copied into the entry's own fields (the mirror). The file the workflow saw
    (`asset`) must still be the one there, else a newer job has it. An emptied field empties them all."""
    slug = str(args.get("entry") or "").strip()
    row = _row(ctx, slug)
    if row is None:
        raise JobError(f"no entry “{slug}”")
    name, field, ref_field = _entry_args(ctx, args, row)
    held = str(_data(row).get(field) or "").strip()
    if "asset" in args and str(args.get("asset") or "").strip() != held:
        said = f"Skipped: {slug}'s {field} changed after this was asked for; the job asked for since links the file there now."
        return {"result": {"entry": slug, "wrote": [], "skipped": True, "summary": said}, "log": said}
    if not held:
        out = mirror_entry(ctx, slug, field, name, ref_field, "", None)
        said = f"{slug} has no file in {field}: " + (f"emptied {', '.join(out['wrote'])}" if out["wrote"] else "nothing to empty")
        return {"result": {**out, "recording": None, "summary": said}, "log": said}
    try:
        asset = marvin_api.asset(ctx.creds, held)
    except marvin_api.MarvinError as e:
        raise JobError(f"no file “{held}” in {slug}'s {field} ({str(e).splitlines()[0][:160]})") from e
    if str(asset.get("id")) != held:
        raise JobError(f"{slug}'s {field} holds “{held}”, which is not a file's id")
    rec, made = find_or_create(ctx, asset, recording.kind_guess(str(asset.get("mimeType") or ""), str(asset.get("name") or "")))
    if made or _data(rec).get("status") in (None, "", "new", "failed"):
        ctx.note(f"{rec['slug']} is not described yet: describing it first")
        media_describe({"job": job_slug, "kind": DESCRIBE, "args": {"recording": rec["slug"]}}, ctx)
        rec = _row(ctx, str(rec["slug"])) or rec
    out = mirror_entry(ctx, slug, field, name, ref_field, held, rec)
    said = f"{slug} ↔ {rec['slug']}" + (" (mirror off)" if name is None else f" ({name})") + ": "
    said += (", ".join(out["wrote"]) + " written" if out["wrote"] else "nothing to change") if not out.get("skipped") else out["summary"]
    heard = {}
    if library.flag(args.get("transcribe"), False) and not out.get("skipped"):
        heard = _queue_hearing(ctx, job_slug, rec, {"entry": slug, "field": field, "mirror": name or "none", "ref_field": ref_field}, str(row.get("title") or slug))
        said += f"; {heard['words']}"
    return {"result": {**out, "recording": str(rec["slug"]), "asset": held, "created": made, **heard, "summary": said}, "log": said}


@job_kind(
    LINK,
    description="Join a Recording to what uses its file. Given an entry (a Studio beat, take, sound or speech line) and the field holding its file: find or make the file's Recording (described first when it is new), name it in the entry's `recording` field and copy the Recording's facts into the fields the entry has always kept them in (the mirror: a beat's clip_seconds, clip_width, clip_height, clip_has_audio, clip_poster, clip_text, clip_words; a take's, a sound's or a line's length, waveform and levels), writing only what differs, never the file's field itself; an emptied field empties them. With `transcribe`, a Recording with sound not heard yet is sent to the transcriber, which copies the words in once heard. Given only a file or a Recording: join the Recording to the Transcript made earlier from its file, both ways. Yes/no arguments, read as a job or a run form sends them (true or yes): `mirror` (beat-clip, take, sound or line; yes, the default, for the map of the entry's type; no or none for only the `recording` field) and `transcribe`",
    inputs={
        "entry": {"type": "string", "required": False, "description": "the entry's slug (a beat, take, sound or speech line)"},
        "field": {"type": "string", "required": False, "description": "the entry's field holding the file (clip for a beat's clip, else audio)"},
        "asset": {"type": "asset", "required": False, "accepts": ["audio/*", "video/*"], "description": "with an entry: the file the field held when this was asked for (a job for a file since replaced does nothing); alone: the audio or video file (its slug or id)"},
        "recording": {"type": "string", "required": False, "description": "or, alone, the Recording entry's slug"},
        "ref_field": {"type": "string", "required": False, "description": "the entry's field naming its Recording (recording by default)"},
    },
    needs=["ffmpeg"],
)
def media_link(job: dict, ctx: Context) -> dict:
    """An entry → its file's Recording, named and mirrored; or a Recording (by its slug, or its file's) → joined to its file's Transcript."""
    args = _args(job)
    if str(args.get("entry") or "").strip():
        return link_entry(ctx, args, str(job.get("job") or ctx.name or ""))
    ref, rec_ref = str(args.get("asset") or "").strip(), str(args.get("recording") or "").strip()
    if rec_ref:
        rec = _row(ctx, rec_ref)
        if rec is None:
            raise JobError(f"no Recording “{rec_ref}”")
    elif ref:
        try:
            asset_id = str(marvin_api.asset(ctx.creds, ref)["id"])
        except marvin_api.MarvinError as e:
            raise JobError(f"no file “{ref}” ({str(e).splitlines()[0][:160]})") from e
        rec = next(iter(recordings_of(ctx, asset_id)), None)
        if rec is None:
            said = f"“{ref}” has no Recording: nothing to join. Describe it first (media-describe), which makes one."
            return {"result": {"recording": None, "asset": asset_id, "skipped": True, "summary": said}, "log": said}
    else:
        raise JobError("media-link needs args.asset (the file's slug or id) or args.recording (a Recording's slug)")
    out = link_recording(ctx, rec)
    if out["transcript"] is None:
        said = f"{out['recording']}: no Transcript was made from its file"
    else:
        said = f"{out['recording']} ↔ {out['transcript']}: " + (", ".join(out["wrote"]) + " written" if out["wrote"] else "joined already")
    return {"result": {**out, "summary": said}, "log": said}


# ── media-backfill ──────────────────────────────────────────────────────────
LIST_PAGE = 100  # files per page of the library's list
QUERY_PAGE = 500  # entries per page of a query (Marvin's QUERY_MAX_ROWS)
MAX_PAGES = 200  # 20,000 files: far past any library this was written for, and a stop for a list that never ends
SHOWN = 1000  # files the plan names under each reason: every one in a library of this size (all are counted); a guard on the job's result size
LIMIT, MAX_LIMIT = 50, 500


def _page_of(body) -> list[dict]:
    return body if isinstance(body, list) else (body or {}).get("items", [])


def library_files(ctx: Context, types: tuple[str, ...], *, trashed: bool = False) -> list[dict]:
    """Every audio or video file in the Assets library (or, with `trashed`, its Trash), oldest first. Marvin's list pages with `limit` and
    `offset` (it ignores `per_page`, and gives every file at once without a limit), sorts by when a file was added (`sort=oldest`, then name
    and id) without returning that date, and says how many there are only in a header this client does not read: so pages are asked for
    until one comes back short. A file seen twice (one added while paging) is kept once."""
    rows: list[dict] = []
    seen: set[str] = set()
    for page in range(MAX_PAGES):
        params = [("asset_type", t) for t in types] + [("sort", "oldest"), ("limit", LIST_PAGE), ("offset", page * LIST_PAGE)]
        if trashed:
            params.append(("trashed", "true"))
        got = _page_of(json.loads(marvin_api.request(ctx.creds, "/api/platform/assets?" + urlencode(params))))
        for row in got:
            if str(row.get("id")) not in seen:
                seen.add(str(row.get("id")))
                rows.append(row)
        if len(got) < LIST_PAGE:
            return rows
    raise JobError(f"the library lists more than {MAX_PAGES * LIST_PAGE} files: too many for one backfill")


def all_entries(ctx: Context, spec: dict) -> list[dict]:
    """Every entry a query matches, a page at a time (marvin_api.query asks for one page only)."""
    rows: list[dict] = []
    for page in range(MAX_PAGES):
        body = json.dumps({"spec": spec, "limit": QUERY_PAGE, "offset": page * QUERY_PAGE}).encode()
        got = json.loads(marvin_api.request(ctx.creds, "/api/platform/entries/query", method="POST", data=body, content_type="application/json")).get("entries", [])
        rows.extend(got)
        if len(got) < QUERY_PAGE:
            return rows
    raise JobError(f"more than {MAX_PAGES * QUERY_PAGE} entries match {spec}")


def recorded_files(ctx: Context) -> dict[str, str]:
    """{asset id: `live` or `trashed`}: the files that have a Recording, and where it is. A live Recording wins over one in the Trash."""
    out = {str(_data(r).get("asset")): "trashed" for r in all_entries(ctx, {"entry_type": recording.ENTRY_TYPE, "status": "trashed"}) if _data(r).get("asset")}
    out.update({str(_data(r).get("asset")): "live" for r in all_entries(ctx, {"entry_type": recording.ENTRY_TYPE}) if _data(r).get("asset")})
    return out


def voice_previews(ctx: Context) -> set[str]:
    """The files a `voice` entry (Screenplay Studio's) names as its preview; none where there is no such type."""
    try:
        return {str(_data(r)["preview"]) for r in all_entries(ctx, {"entry_type": "voice"}) if _data(r).get("preview")}
    except marvin_api.MarvinUnreachable:
        raise
    except marvin_api.MarvinError as e:
        ctx.note(f"the voices could not be read ({str(e).splitlines()[0][:120]}): voice previews are known by their name only")
        return set()


def plan_files(rows: list[dict], trash: list[dict], *, recorded: dict, previews: set, include_worker_files: bool, min_bytes: int) -> tuple[list[dict], dict, dict]:
    """(the files to give a Recording, in order; {reason: count}, the candidates first; {reason: [the first SHOWN files, each with why]})."""
    todo: list[dict] = []
    counts: dict[str, int] = {"candidates": 0}
    shown: dict[str, list[dict]] = {}
    for row in rows:
        why = library.reason(row, recorded=recorded, previews=previews, include_worker_files=include_worker_files, min_bytes=min_bytes)
        if why is None:
            todo.append(row)
            continue
        counts[why[0]] = counts.get(why[0], 0) + 1
        if len(shown.setdefault(why[0], [])) < SHOWN:
            shown[why[0]].append({"asset": str(row.get("id")), "name": row.get("name"), "type": row.get("mimeType"), "bytes": row.get("fileSize"), "why": why[1]})
    counts["candidates"] = len(todo)
    if trash:
        counts["trashed"] = len(trash)
        shown["trashed"] = [{"asset": str(r.get("id")), "name": r.get("name"), "type": r.get("mimeType"), "bytes": r.get("fileSize"), "why": "in the Trash"} for r in trash[:SHOWN]]
    return todo, counts, shown


def _left_out(counts: dict) -> str:
    parts = [f"{n} {why}" for why, n in sorted(counts.items(), key=lambda kv: -kv[1]) if why != "candidates" and n]
    return ", ".join(parts) or "nothing"


def _backfill_one(ctx: Context, row: dict, job_slug: str, *, describe: bool, hear: bool) -> dict:
    """One file: its Recording found or made, described (media-describe's own logic, here in this job), joined to an older Transcript of the
    file (media-link's), and heard if asked (media-transcribe's, unless a Transcript of it exists already). A failure is this file's
    answer, not the batch's; only Marvin out of reach stops the batch. Each file is downloaded into a folder of its own, removed after it."""
    asset_id = str(row["id"])
    name = str(row.get("name") or row.get("slug") or asset_id)
    out: dict = {"asset": asset_id, "name": name}
    sub = Context(creds=ctx.creds, work=ctx.work / recording.slug_for(asset_id), name=ctx.name, notes=ctx.notes, began=ctx.began)
    sub.work.mkdir(parents=True, exist_ok=True)
    try:
        rec, made = find_or_create(sub, row, recording.kind_guess(row.get("mimeType"), name))
        rec_slug = str(rec["slug"])
        out.update(recording=rec_slug, created=made)
        if describe:
            said = media_describe({"job": job_slug, "kind": DESCRIBE, "args": {"recording": rec_slug}}, sub)["result"]
            out["described"] = not said.get("skipped")
            if said.get("duration_seconds") is not None:
                out["seconds"] = said["duration_seconds"]
        linked = link_recording(sub, _row(sub, rec_slug) or rec)
        if linked["transcript"]:
            out["transcript"] = linked["transcript"]
        if hear and linked["transcript"]:
            out["transcribed"] = f"no: it has a Transcript already ({linked['transcript']})"
        elif hear:
            files_slug = f"{job_slug}-{rec_slug}" if job_slug else rec_slug
            heard = transcribe_recording(sub, {"recording": rec_slug}, job_slug, files_slug=files_slug, kind=BACKFILL)["result"]
            out["transcribed"] = heard.get("summary") or (f"{heard.get('words', 0)} words" if not heard.get("skipped") else "skipped")
    except marvin_api.MarvinUnreachable:
        raise
    except Exception as e:  # noqa: BLE001 — one file that cannot be read, described or heard is said, and the batch goes on
        out["error"] = (str(e).splitlines() or [type(e).__name__])[0][:300]
    finally:
        shutil.rmtree(sub.work, ignore_errors=True)
    return out


def _outcome(out: dict) -> str:
    if out.get("error"):
        return f"FAILED: {out['error']}"
    said = ("made " if out.get("created") else "found ") + str(out.get("recording"))
    if "described" in out:
        said += ", described" + (f" ({out['seconds']:g} s)" if isinstance(out.get("seconds"), (int, float)) else "") if out["described"] else ", described already"
    if out.get("transcript"):
        said += f", joined to {out['transcript']}"
    if out.get("transcribed"):
        said += f"; transcribed: {out['transcribed']}"
    return said


# ── media-backfill with `searchable`: the speech of Recordings heard before, into their files' descriptions ──
SPEECH_REASONS = {
    "written": "the speech was written to the file's description (it was empty)",
    "refreshed": "the worker's own description was written again",
    "would-write": "dry run: the file's description is empty, and the speech would be written to it",
    "written-already": "the file's description holds its speech already (written by this worker, unchanged since)",
    "kept": "the file's description was written by a person: left as it is",
    "not-transcribed": "the Recording has not been heard (no words, no Transcript)",
    "no-speech": "nothing was said in it (status no-speech)",
    "no-transcript": "the Recording says it was heard, but neither its words (with times) nor a Transcript's timestamped file are there",
    "no-file": "the Recording names no file, or one that is gone",
    "in-trash": "the file is in the Trash",
    "other-kind": "not of the kinds asked for",
    "failed": "the description could not be written (said in the log)",
}


def _speech_source(ctx: Context, rec: dict) -> "tuple[str, str, str]":
    """(where the timestamped lines come from: `words` or `file`, the lines (for words) or the file's id (for a file), the Transcript's
    slug). The Recording's words when every one has a start time (no model is run, nothing downloaded); else its Transcript's `timestamped`
    file. ("", "", slug) when there is neither."""
    data = _data(rec)
    found = searchable.lines_from_words(data.get("words"))
    tr = _transcript_of(ctx, rec) if data.get("transcript") or data.get("status") == "transcribed" else None
    tr_slug = str(tr["slug"]) if tr else ""
    if found:
        return "words", found, tr_slug
    held = _data(tr).get(TRANSCRIPT_FIELD["timestamped"]) if tr else None
    if isinstance(held, str) and held.strip():
        return "file", held.strip(), tr_slug
    return "", "", tr_slug


def _speech_one(ctx: Context, rec: dict, job_slug: str, *, dry: bool, types: tuple[str, ...]) -> dict:
    """One Recording: its file's description given the speech, or the reason it is not. Nothing is read twice that need not be: the
    file's description is looked at before any transcript file is downloaded."""
    data = _data(rec)
    out: dict = {"recording": rec.get("slug"), "asset": data.get("asset")}
    if data.get("kind") in ("audio", "video") and data["kind"] not in types:
        return {**out, "outcome": "other-kind"}
    if data.get("status") == "no-speech":
        return {**out, "outcome": "no-speech"}
    if data.get("status") != "transcribed" and not data.get("words") and not data.get("transcript"):
        return {**out, "outcome": "not-transcribed"}
    asset = _find_asset(ctx, str(data.get("asset") or "")) if data.get("asset") else None
    if asset is None:
        trashed = data.get("asset") and _trashed_asset(ctx, str(data["asset"]))
        return {**out, "outcome": "in-trash" if trashed else "no-file"}
    out["name"] = asset.get("name")
    whose = searchable.owner(asset)
    if whose != "empty":
        return {**out, "outcome": "kept" if whose == "person" else "written-already"}
    source, got, tr_slug = _speech_source(ctx, rec)
    if not source:
        return {**out, "outcome": "no-transcript"}
    out["from"] = source
    if dry:
        return {**out, "outcome": "would-write"}
    lines = got
    if source == "file":
        path = ctx.work / f"{rec.get('slug')}.timestamped.txt"
        marvin_api.download_asset(ctx.creds, got, path)
        lines = path.read_text(encoding="utf-8")
        path.unlink(missing_ok=True)
    outcome, said = write_speech(ctx, asset, lines, kind=BACKFILL, job_slug=job_slug, transcript=tr_slug, refresh=False)
    return {**out, "outcome": outcome, "said": said}


def _trashed_asset(ctx: Context, ref: str) -> bool:
    try:
        return bool(marvin_api.asset(ctx.creds, ref).get("trashedAt"))
    except marvin_api.MarvinUnreachable:
        raise
    except marvin_api.MarvinError:
        return False


def backfill_speech(ctx: Context, job_slug: str, *, dry: bool, limit: int, types: tuple[str, ...]) -> dict:
    """media-backfill with `searchable`: every live Recording, oldest first, its speech written to its file's description where that is
    empty (write_speech; never a person's, never again over the worker's own). A dry run writes nothing and says what a run would do; a
    run writes at most `limit` descriptions and is safe to run again (those written are passed over as written already)."""
    recs = all_entries(ctx, {"entry_type": recording.ENTRY_TYPE, "sort": {"by": "created_at", "direction": "asc"}})
    ctx.note(f"{len(recs)} Recordings; " + ("dry run: nothing is written" if dry else f"writing at most {limit} descriptions"))
    counts: dict[str, int] = {}
    shown: dict[str, list[dict]] = {}
    writes = 0
    stopped = None
    for rec in recs:
        if not dry and writes >= limit:
            stopped = f"stopped at the limit of {limit} descriptions: run it again for the rest"
            break
        try:
            out = _speech_one(ctx, rec, job_slug, dry=dry, types=types)
        except marvin_api.MarvinUnreachable:
            raise
        except Exception as e:  # noqa: BLE001 — one Recording whose transcript cannot be read is said, and the batch goes on
            out = {"recording": rec.get("slug"), "outcome": "failed", "said": (str(e).splitlines() or [type(e).__name__])[0][:300]}
        why = out.pop("outcome")
        counts[why] = counts.get(why, 0) + 1
        if len(shown.setdefault(why, [])) < SHOWN:
            shown[why].append(out)
        if why in ("written", "refreshed", "failed"):
            writes += why != "failed"
            ctx.note(f"{out['recording']}: {out.get('said') or why}")
    order = [k for k in SPEECH_REASONS if counts.get(k)]
    said = ("Dry run: " if dry else "") + ", ".join(f"{counts[k]} {k}" for k in order) + "."
    if dry and counts.get("would-write"):
        said += " Run it with dry_run no to write them."
    if stopped:
        said += " " + stopped + "."
    result = {"dry_run": dry, "searchable": True, "kinds": list(types), "recordings": len(recs), "counts": counts, "remaining": bool(stopped),
              "outcomes": {k: {"count": counts[k], "meaning": SPEECH_REASONS[k], "recordings": shown[k]} for k in order}, "summary": said}  # fmt: skip
    return {"result": result, "log": said}


TRANSCRIBE_WARNING = "If the workflow “Media: transcribe each new recording” is on, every Recording described here is transcribed too (CPU)."


@job_kind(
    BACKFILL,
    description="Give the audio and video files already in the Assets library a Recording: a person's own recordings and uploads that have none yet. Left out, each with its reason: files in the Trash, files with a Recording (or one in the Trash), versions of another file, files a service made (origin generated: ElevenLabs takes and sounds), ElevenLabs voice previews, and anything a worker made (metadata.worker or metadata.kind; include_worker_files takes those too). A dry run (the default) writes nothing and returns the plan: the count for each reason, the first `limit` files that would get a Recording, and the files left out with why. A real run (dry_run false) does at most `limit` files, oldest first: makes each one's Recording (rec-<12 characters of its id>), describes it (`describe`, default true), joins it to an older Transcript of the file, and transcribes it if asked (`transcribe`, default false: 1 to 1800 seconds, minutes of CPU each). Run it again for the next files: those done have a Recording and are passed over; `after` (the result's `next`) starts after the last one done. With `searchable` (default false) it does something else: it goes over the Recordings heard before and writes what was said in each into its file's description (a line naming the file, then the words with times, [h:mm:ss] text a line each), so Marvin's AI search finds it; from the Recording's words with their times, else its Transcript's timestamped file (no model is run). Only a file whose description is empty: one a person wrote, or the worker wrote already, is left alone. A dry run (the default) writes nothing and says what a run would do; a run writes at most `limit` descriptions and can be run again safely. `describe`, `transcribe`, `dry_run`, `searchable` and `include_worker_files` take true or false (or yes or no)",
    inputs={
        "limit": {"type": "integer", "required": False, "description": f"at most this many files (default {LIMIT}, at most {MAX_LIMIT}); in a dry run, how many are listed"},
        "kinds": {"type": "string", "required": False, "enum": ["audio", "video", "both"], "description": "which files: audio, video or both (default)"},
        "after": {"type": "string", "required": False, "description": "start after this file (a file's id: the `next` a run gave)"},
        "min_bytes": {"type": "integer", "required": False, "description": "leave out files smaller than this many bytes"},
    },
    needs=["ffmpeg"],
)
def media_backfill(job: dict, ctx: Context) -> dict:
    """The library's audio and video files → the plan (a dry run), or a Recording for each of the next `limit` that should have one."""
    args = _args(job)
    dry = library.flag(args.get("dry_run"), True)
    limit = library.whole(args.get("limit"), LIMIT, low=1, high=MAX_LIMIT)
    try:
        types = library.kinds_of(args.get("kinds"))
    except ValueError as e:
        raise JobError(str(e)) from e
    describe, hear = library.flag(args.get("describe"), True), library.flag(args.get("transcribe"), False)
    include_worker_files = library.flag(args.get("include_worker_files"), False)
    min_bytes = library.whole(args.get("min_bytes"), 0, low=0, high=2**53)
    cursor = str(args.get("after") or "").strip() or None
    job_slug = str(job.get("job") or ctx.name or "")
    if library.flag(args.get("searchable"), False):
        return backfill_speech(ctx, job_slug, dry=dry, limit=limit, types=types)

    files = library_files(ctx, types)
    trash = library_files(ctx, types, trashed=True)
    recorded, previews = recorded_files(ctx), voice_previews(ctx)
    ctx.note(f"{len(files)} {'/'.join(types)} files in the library, {len(trash)} in the Trash, {sum(v == 'live' for v in recorded.values())} with a Recording")
    rows, found = library.after(files, cursor)
    if cursor and not found:
        ctx.note(f"the file {cursor} (after) is not in the library any more: from the first file again (those done are passed over)")
    todo, counts, shown = plan_files(rows, trash, recorded=recorded, previews=previews, include_worker_files=include_worker_files, min_bytes=min_bytes)
    batch = todo[:limit]
    following = str(batch[-1]["id"]) if len(todo) > limit else None
    base = {"dry_run": dry, "kinds": list(types), "after": cursor, "library": len(files), "examined": len(rows), "counts": counts}

    if dry:
        said = (
            f"Dry run: {len(todo)} of {len(rows)} files would get a Recording" + (f" (the first {len(batch)} are listed)" if len(todo) > len(batch) else "")
            + f". Left out: {_left_out(counts)}. Nothing was written. " + TRANSCRIBE_WARNING
        )  # fmt: skip
        result = {**base, "candidates": [library.candidate(r) for r in batch], "more": len(todo) - len(batch), "skipped": {
            why: {"count": counts[why], "meaning": library.REASONS[why], "files": shown.get(why, [])} for why in counts if why != "candidates"
        }, "next": following, "summary": said}  # fmt: skip
        return {"result": result, "log": said}

    ctx.note(f"{len(todo)} files to give a Recording; this run does {len(batch)}" + (", describing each" if describe else "") + (" and transcribing each" if hear else ""))
    done: list[dict] = []
    stopped = None
    for n, row in enumerate(batch, 1):
        try:
            out = _backfill_one(ctx, row, job_slug, describe=describe, hear=hear)
        except marvin_api.MarvinUnreachable as e:
            stopped = f"Marvin could not be reached ({str(e).splitlines()[0][:160]}): stopped after {len(done)} files. Run it again to carry on."
            ctx.note(stopped)
            break
        done.append(out)
        ctx.note(f"[{n}/{len(batch)}] {out['name']}: {_outcome(out)}")
    last = str(done[-1]["asset"]) if done else cursor
    following = last if stopped or following else None
    made = sum(1 for o in done if o.get("created"))
    failed = sum(1 for o in done if o.get("error"))
    said = f"{len(done)} files: {made} Recordings made" + (f", {sum(1 for o in done if o.get('described'))} described" if describe else "")
    said += (f", {sum(1 for o in done if o.get('transcript'))} joined to a Transcript") + (f", {failed} failed" if failed else "")
    said += f". {len(todo) - len(done)} still to do" + (f": run again with after={following}" if following else "") + "." if len(todo) > len(done) else ". All done: every file that should have a Recording has one."
    if stopped:
        said += " " + stopped
    result = {**base, "done": done, "made": made, "failed": failed, "remaining": len(todo) - len(done), "next": following, "finished": not following and not stopped, "summary": said}
    return {"result": result, "log": said}
