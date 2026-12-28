# Media_Gen fixes from the router's 5.29 compatibility check

On 2026-12-04 Foundry Router was checked against Media_Gen 5.29.0, read-only, against the live server:
- the tool list (56 tools) with their schemas;
- `media_check_job` on 33 finished jobs, one per tool, both text and `structuredContent`;
- the STOP guard and the bad-id replies;
- the 5.29.0 source from the package.

The router now reads `structuredContent` first, uses `wait_seconds`, and receives the job webhook (v0.181.277-279). These are the Media_Gen-side findings. Keep everything else as it is.

## 1. The structured `eta` is never filled in (low)

`_job_struct` reads `job["eta"]`, but `submit()` keeps the estimate off the job record, so `eta` never appears in `structuredContent`. The router falls back to reading "usually takes about N minutes" from the text.

To fix:
- Store the estimate on the job record when the job is queued: seconds, plus the text form.
- Include it as `eta` (seconds) and `eta_text`.

## 2. The STOP line names a UTC clock time (low)

"STOP: ... check again after 03:05" is UTC: the probe ran at about 21:03 local time. A chat user reads it as their local time. The router now rewrites it as "in about N minutes" before the model sees it.

To fix, say both, or only the relative time: "check again in about 5 minutes (after 03:05 UTC)".

## 3. Wrong mime for .ass subtitles (low)

`add_captions` lists its `.ass` file with mime `audio/aac` (Python's mimetypes guess). The router's extension check copes, but a client that trusts the mime would treat it as audio.

To fix, map `.ass` to `text/x-ssa`, and `.srt` / `.vtt` explicitly too.

## 4. `media_list_jobs` stops at 50 (note)

Older jobs can only be found with `search_library`. Either add an `offset` / `before` parameter, or say in the reply that older jobs are found with `search_library`.

## 5. Confirmed working

- `structuredContent` on protocol 2025-06-18 and later.
- Long-poll: each call waits the full `wait_seconds`, and `media_status` answers during a wait.
- The STOP guard; the bad-id replies.
- The webhook v2 signature (`"<ts>." + body`).
- Uploads (5.28.18), private-library `no-store`, the refusal texts.

## When done

List each item as fixed, changed or left, with the version, the package name and Victor's rebuild steps.
