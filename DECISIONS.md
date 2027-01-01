# Decisions

Accepted design decisions. Format: context → decision → consequences.
Numbered sequentially; superseded decisions are marked, never deleted.

## D-001 — FFmpeg/ffprobe as the editing engine (external binaries)

- **Context:** the tool must actually cut and join video. Pure-Python
  options are inadequate for real editing; FFmpeg is the de facto engine.
- **Decision:** shell out to `ffmpeg`/`ffprobe` as external binaries.
  Verified build: gyan.dev full build
  `2024-10-17-git-e1d1ba4cbc-full_build-www.gyan.dev`.
- **Consequences:** FFmpeg is a hard external requirement (documented in
  README/USAGE); invocation must be argv-based (never `shell=True`), with
  timeouts and stderr capture for diagnostics.

## D-002 — Official MCP Python SDK v2, stdio transport in production

- **Context:** installed SDK is `mcp` 2.3.0 — the v2 line, where
  `FastMCP` was renamed to `MCPServer` (`mcp.server.mcpserver`). The v1
  import path raises a migration error.
- **Decision:** build on the v2 API (`MCPServer`, `@server.tool()`);
  production server runs over **stdio**, spawned by the MCP host.
  Pin `mcp>=2.3.0,<3`.
- **Consequences:** code targets v2 result shapes (snake_case:
  `server_info`, `is_error`); migration guides for future majors recorded
  in PROJECT_STATUS. Pinning avoids silent v3 breakage.

## D-003 — Non-destructive editing

- **Context:** agents must never be able to damage source footage.
- **Decision:** `input/` is treated as read-only by the server. All renders
  go to `output/`. A tool **refuses to overwrite** an existing output file —
  the caller must pick a new name or delete the old file explicitly.
- **Consequences:** output names must be unique per render; `output_name`
  parameters are sanitized (no path separators, no traversal) and validated.

## D-004 — No shell exposure; fixed tool surface

- **Context:** an unrestricted "run any ffmpeg command" tool would defeat
  the safety model and the point of the exercise.
- **Decision:** the MCP surface is a fixed set of purpose-built tools
  (see `docs/MCP_TOOLS.md`). No generic command-execution tool, ever.
  FFmpeg is invoked internally with argv lists (`shell=False`).
- **Consequences:** new capabilities require new, reviewed tools; error
  messages must be actionable without exposing the command line.

## D-005 — Path containment

- **Context:** agents pass file paths; malicious or buggy paths must not
  escape the project.
- **Decision:** every path argument is resolved against the project root;
  absolute paths outside the root, `..` traversal, and symlink escapes are
  rejected. Writes are permitted **only** under `output/`. Inputs are opened
  read-only.
- **Consequences:** a single `project.py` module owns resolution and
  containment; all tools go through it (no ad-hoc `os.path` joins).

## D-006 — Progress files as source of truth

- **Context:** long multi-milestone build; state must survive context loss.
- **Decision:** `PROJECT_STATUS.md`, `CHANGELOG.md`, `DECISIONS.md`, and
  `TODO.md` in `video-editor/` are authoritative and updated after every
  significant task. Reports to the user are concise; commands are never
  claimed to have run without evidence.
- **Consequences:** each milestone ends with a progress-file update commit
  to these files (working tree; git commits only when the user asks).

## D-007 — HTTP transport for agent-side testing; stdio for production

- **Context:** the DSH confinement blocks named pipes, so an agent-spawned
  server's stdout cannot be captured from the agent shell (documented
  boundary, not an ACL bug). A real MCP host spawns servers outside that
  confinement.
- **Decision:** production server = stdio. Agent-side verification/tests use
  `transport="streamable-http"` on `127.0.0.1` with a fixed test port.
- **Consequences:** server code must stay transport-agnostic (it is — both
  are `MCPServer.run(...)` modes); test harness connects via
  `streamable_http_client`. No ACL escalation requests will be made for
  this.

## D-008 — Minimal dependencies; FFmpeg path resolution strategy

- **Context:** "minimal deps" was an explicit requirement; FFmpeg location
  varies by machine.
- **Decision:** the only pip dependency is `mcp`. FFmpeg discovery order:
  `VIDEO_EDITOR_FFMPEG` / `VIDEO_EDITOR_FFPROBE` env vars → `PATH` lookup.
  No hardcoded machine-specific paths in code.
- **Consequences:** `get_project_status` reports FFmpeg availability so a
  misconfigured host fails visibly, not mysteriously.

## D-009 — Repo layout: project under `video-editor/` in the existing repo

- **Context:** the workspace root (`D:\Workspace\Programming\AI\SyntFrame`)
  is already a git repo containing `venv/`; the tool spec places all project
  content under `video-editor/`.
- **Decision:** all project files live under `video-editor/`; the venv stays
  at the workspace root and is shared. No nested git repo.
- **Consequences:** `run_server.py` bootstrap lives at `video-editor/` and
  adds `src/` to `sys.path` (no packaging/`pip install -e` needed).

## D-010 — Tools live in `tools/` modules with a per-milestone `register(server)`

- **Context:** the tool surface grows across milestones (inspection → editing
  → outputs); registration must stay centralized and reviewable (D-004).
- **Decision:** `src/video_editor/tools/` holds one module per milestone area
  (`inspection.py` for M3; `editing.py` / `outputs.py` planned for M4). Each
  exposes `register(server)`, called from `create_server()` in `server.py`.
  Tools are declared with the SDK v2 decorator
  `@server.tool(name=..., title=..., description=...)` — the v2 surface has
  no `register_tool`-style API; the decorator is the only registration path
  (confirmed against mcp 2.3.0).
- **Consequences:** adding a capability means adding one decorated function
  in the matching module; `server.py` stays a thin composition root.

## D-011 — Tool result and error contract

- **Context:** clients need machine-readable success payloads and actionable
  failure messages; the SDK already maps raised exceptions to
  `is_error=True` results.
- **Decision:** tool handlers return plain `dict`s (the SDK serializes them
  as JSON text). Anticipated failures — path-safety violations, missing
  files, FFmpeg/ffprobe problems, invalid parameters — raise `ToolError`
  with an actionable message; the client receives `is_error=True` plus that
  text. Unexpected exceptions are not caught inside tools; they fall through
  to the SDK's crash handling (generic client message, server-side
  traceback). FFmpeg failures include the bounded stderr tail (≤2 KB) from
  D-001.
- **Consequences:** tests assert both shapes: JSON payload on success,
  `ToolError` / `is_error` message text on failure. No tool ever returns a
  raw command line.

## D-012 — `get_project_status` derives state live; progress files are not parsed

- **Context:** the original architecture sketch had `get_project_status`
  read the markdown progress files; that couples the server to its own
  documentation and adds a parse-failure mode.
- **Decision:** the tool reports live, authoritative state instead: server
  identity, directory readiness, FFmpeg toolchain versions, per-category
  input counts, and the current `output/` inventory. The markdown progress
  files (D-006) remain the source of truth for humans/agents reading the
  repo; the server never reads or writes them.
- **Consequences:** no `state.py` module (dropped from the plan); status is
  always truthful at call time. A future render log under `output/` may be
  appended by the server itself (backlog).

## D-013 — Render strategy: trim always re-encodes; concat copies when compatible, else normalizes

- **Context:** cutting and joining video must produce playable output. A
  blind stream-copy of mismatched inputs yields a broken/unplayable file; a
  blind re-encode of already-compatible inputs wastes time and quality.
- **Decision:** `trim_video` always re-encodes (libx264 `-crf 18 -preset
  medium` + AAC 192k + `+faststart`) so the cut is frame-accurate at the
  requested `start`/`end`. `concatenate_videos` probes every input first: if
  all inputs are compatible (same video codec/resolution/fps/pix_fmt and the
  same audio signature), it joins via the concat demuxer with **stream copy**
  (`method="copy"`); otherwise it re-encodes through a normalizing
  `filter_complex` chain — scale/pad to the first input's geometry, fps and
  audio normalization, silent audio for inputs without audio (`method="re-encode"`).
- **Consequences:** the result's `method` field tells the agent which path
  ran, so behavior is transparent. The copy path is fast and lossless; the
  normalize path guarantees one consistent output stream layout. Edits use a
  longer FFmpeg timeout (600 s) than inspection (300 s).

## D-014 — One ffprobe summary shape, shared by input and output inspection

- **Context:** inspecting input files (`get_media_info`) and inspecting
  rendered outputs (`get_output_info`) both need an ffprobe summary;
  duplicating the parsing logic invites drift between the two shapes.
- **Decision:** `media/probe.py` exposes a single summary shape —
  `{format: {container, duration_seconds, size_bytes, bit_rate_bps}, video:
  [...], audio: [...], other_streams}` — built from `-show_format
  -show_streams` JSON. `get_media_info` returns `{path, size_bytes,
  **summary}`; `get_output_info` returns `{name, path, size_bytes,
  **summary}`. Low-level subprocess handling stays in `media/ffmpeg` (D-001);
  `probe.py` only parses and shapes.
- **Consequences:** one parser, one shape; agents use identical field names
  for inputs and outputs. An unparseable probe surfaces as a `ToolError`
  with an actionable message rather than a raw ffprobe dump.

## D-015 — Deterministic default output names derived from the input stem

- **Context:** the original spec used timestamped default names
  (`concat_<n>clips_<timestamp>.mp4`), which are non-deterministic, can
  collide across runs, and make re-renders hard to predict for an agent.
- **Decision:** default output names are derived deterministically from the
  input: trim → `{stem}_trimmed.mp4`; concatenate → `{first_stem}_concat.mp4`.
  No timestamps. If the derived name already exists, the tool refuses with a
  clean `ToolError` (D-003) — the caller picks a new `output_name` or deletes
  the old file explicitly.
- **Consequences:** outputs are predictable and reproducible; re-running the
  same edit without renaming fails cleanly instead of silently overwriting.
  The "UTC timestamp in default names" convention (MCP_TOOLS.md) is dropped.

## D-016 — Concat pads audio-less inputs with exact-length silence

- **Context:** a concat over clips where some carry audio and some do not
  cannot stream-copy (their audio signatures differ), and a naive
  `filter_complex` would fail on the missing audio track.
- **Decision:** when normalizing, every input is given an audio track; an
  input without audio receives silent audio (`anullsrc`) sized to its probed
  duration, so the filter graph always has a matching audio stream and A/V
  stay in sync. Compatible inputs still take the D-013 copy fast path.
- **Consequences:** mixed audio/video input sets concatenate cleanly into one
  valid timeline. The silent padding is exactly the input's duration, so no
  drift is introduced; the result's `method` field reveals whether copy or
  normalize ran.

## D-017 — Output inventory skips the `.gitkeep` placeholder

- **Context:** `output/` ships with a `.gitkeep` so the directory is tracked
  in git; an output listing would otherwise report this placeholder as a file.
- **Decision:** `tools/common.py::output_inventory()` — used by
  `list_output_files` and `get_project_status` — skips `.gitkeep`. This
  refines D-012's live `output/` inventory.
- **Consequences:** output listings and counts/sizes reflect only real
  renders; `.gitkeep` remains in the repo but is invisible to the tool
  surface.

## D-018 — Asset registry tracks media lineage alongside the files

- **Context:** renders, trims, and compositions form chains (source clip →
  trimmed clip → composed output), but nothing recorded which file came from
  which. After a rename or delete, provenance was unrecoverable, and agents
  could not ask "what is this output derived from?" or "what depends on this
  clip?".
- **Decision:** a JSON asset registry at `.registry/assets.json` (gitignored,
  written atomically via temp file + `os.replace`) records one entry per
  known asset: `path` (project-relative, the key), `kind` (`input`/`output`),
  `sources` (project-relative paths this asset was derived from), `version`
  (bumped on re-registration), `status` (`ok`/`renamed`/`deleted`), and
  timestamps. `missing` is computed live from the filesystem, never stored.
  Four tools expose it: `register_asset`, `list_assets`, `get_asset_info`,
  `get_asset_history` (BFS over the lineage, with cycle guards and stubs for
  unregistered sources). `rename_output` and `delete_output` keep the registry
  in sync (`mark_renamed` / `mark_deleted`, best-effort and logged, never
  failing the underlying operation). Editing tools accept any registered
  asset path as input via `project.resolve_chain_input()`, so outputs can be
  fed back into new edits. A corrupt registry file is quarantined
  (`assets.json.corrupt-<stamp>`) and rebuilt fresh; individual malformed
  entries are skipped without taking down the rest.
- **Consequences:** provenance survives renames and deletes (tombstones keep
  the lineage visible); re-registering a replaced file bumps its version so
  stale chains are detectable; the registry is advisory — a lost registry
  costs lineage history, never the media or the ability to edit.

## D-019 — Registry problems are advisory, never fatal to media operations

- **Context:** D-018 introduced the asset registry, but the code had to
  decide what happens when the registry misbehaves: a corrupt file, a
  failed auto-registration, or a missing entry must not turn a successful
  render into a tool error, or a single bad entry must not hide the rest of
  the registry.
- **Decision:** registry access is strictly advisory. Auto-registration and
  lineage sync calls are best-effort and logged; a failure there adds a
  `registry_warning` to the result instead of failing the tool. A corrupt
  registry file is quarantined and rebuilt fresh (D-018); individual
  malformed entries are skipped per-entry. `list_timeline_projects` follows
  the same rule: an unreadable project document is reported as
  `{name, error}` instead of breaking the listing.
- **Consequences:** media tools stay resilient — the registry can lose data
  without ever blocking edits or renders; corruption degrades per-entry, not
  globally; clients can still rely on the media result and treat registry
  warnings as informational.

## D-020 — Edits chain: any media input may be an earlier render, and renders auto-register lineage

- **Context:** with the registry in place (D-018), the next question was how
  far edits could chain. Trims, effects, compositions, and concatenations
  should be able to consume earlier renders (a trim of a composed output, a
  re-trim of a re-trim), and every render should record what it was derived
  from without the agent having to remember to call `register_asset`.
- **Decision:** all media tools resolve inputs through
  `project.resolve_chain_input()`: footage under `input/`, resources under
  `resources/`, and earlier renders under `output/` are all valid inputs,
  with the same path-safety rules (no traversal, no root escape, file must
  exist). Every render additionally auto-registers via
  `asset_registry.register_render()` (advisory, D-019), capturing the source
  list as lineage; `register_asset` remains available for manual entries.
- **Consequences:** edit chains of arbitrary depth work out of the box;
  lineage is recorded automatically, so `get_asset_history` is useful without
  extra bookkeeping; the registry stays the only place lineage lives, and
  losing it never blocks an edit (D-019).

## D-021 — Timeline projects are persistent JSON plans, built with the shared join strategy (M5.1)

- **Context:** M4 tools handle one edit at a time; multi-clip sequences had
  to be rebuilt by hand from clip lists kept outside the server. A timeline
  needed persistence (survive sessions), a record of what was built, and a
  build path that reuses the established join rules instead of inventing
  new ones.
- **Decision:** a timeline project is a JSON document at
  `projects/<name>.json` (versioned, format-checked, written atomically per
  D-018) holding `clips` and `builds`. Clips are *references*, not copies:
  each stores a project-relative path (resolved via `resolve_chain_input`,
  D-020, so footage, resources, and earlier renders are all valid clips), a
  probe snapshot taken at add time, and a stable `clip_<n>` id; adding the
  same file twice is allowed. `build_timeline` re-probes every clip at build
  time (the file on disk is the truth), joins them through
  `tools/common.run_concat()` (D-013: stream copy when compatible, otherwise
  a normalizing re-encode with silent audio for clips without any), renders
  into `output/` only and never overwrites (D-003), and appends a `build_<n>`
  history entry; a failed build-record append is a warning, not a failure
  (D-019). Project documents are deleted only by explicit
  `delete_timeline_project`; existing renders are kept. Six tools:
  `create_timeline_project`, `add_timeline_clip`, `build_timeline`,
  `list_timeline_projects`, `get_timeline_project`,
  `delete_timeline_project`.
- **Consequences:** sequences persist across sessions and are inspectable as
  plain JSON; builds are reproducible from the project record; clip paths
  can point at any chained media (D-020), so timelines can compose earlier
  renders; corrupt or deleted media fails with a clear per-clip message at
  build time instead of an opaque FFmpeg error.

## D-022 — Timeline clips are placed on tracks at frame positions

- **Context:** the M5.1 timeline (D-020, D-021) stored clips as an ordered
  list of path references: a build concatenated whatever `clip_ids` listed.
  That model cannot express a sequence — parallel video and audio layers,
  clips placed at specific frames, source trimming, per-clip volume — so a
  project could only ever be a linear playlist. Real editing needs placement.
- **Decision:** a project document gains `tracks` — new projects start with
  `track_1` (video) and `track_2` (audio), and `add_timeline_track` adds
  more — and clips gain placement: `track`, `start_frame` (default: first
  free frame on the track), `source_in_frame`/`source_out_frame` (source
  trim; out defaults to the end), and `volume` (default 1.0). Placement is
  validated on every write: `add_timeline_clip` and `update_timeline_clip`
  validate the candidate clip *before* anything is written, so an overlap or
  a track-type mismatch fails and leaves the document untouched.
  `build_timeline` runs document validation as a pre-gate: structural
  placement errors refuse the build with a structured error list before
  FFmpeg is invoked, while warnings are advisory (`validation_warnings` in
  the result, D-019). Media existence is deliberately not part of the
  pre-gate — missing files for clips not being built must not block a
  render, and built clips are re-probed anyway (D-021). Clip and track ids
  are retired, never reused (D-021). Three tools land with it:
  `update_timeline_clip`, `remove_timeline_clip`, and `add_timeline_track`;
  the timeline section now has nine tools and the server exposes 35.
- **Consequences:** sequences can express layers, offsets, trims, and volume
  without a new render path — builds still join through
  `tools/common.run_concat()` (D-013). Invalid documents fail fast with a
  structured error list instead of an opaque FFmpeg error. Version-1 project
  documents migrate to the v2 format automatically on load (clips placed back
  to back on the default video track using their probed durations); documents
  of any other unknown version are rejected.

## D-023 — The HTTP server records a PID file and can be stopped with --stop

- **Context:** the streamable-HTTP transport (D-007) is for local testing, and
  a `--http` server is long-lived: it blocks in the very process that started
  it (uvicorn runs in-process, D-007). Once the terminal that launched it is
  gone — or an agent cannot `Ctrl+C` it — there was no way to stop it short of
  hunting for the PID by port and killing it by hand.
- **Decision:** `python run_server.py --http` writes its own PID to
  `video-editor/.server.pid` right before it starts serving, and
  `python run_server.py --stop` reads that file and force-kills the recorded
  process tree with `taskkill /F /T` — the `/T` flag takes down any FFmpeg
  children with it. The PID file is a plain integer, project-level, and is
  already covered by the `*.pid` `.gitignore` rule. The stdio path used by MCP
  hosts writes no PID file (it is not a long-lived, stoppable service). `--stop`
  reports a clean error and exits nonzero when there is nothing to stop, and
  removes a stale PID file left behind by a server that already died. The PID
  write is best-effort: a failure to write it only disables `--stop`, never
  serving. Implemented in `run_server.py` only — no new dependency (no psutil),
  no argparse, no POSIX-only `os.kill`.
- **Consequences:** a `--http` server can be stopped from any shell via
  `run_server.py --stop`, which is exactly what an agent needs to reclaim a
  test server after its originating terminal is gone. The PID file tracks one
  server — the most recently started one — so running several `--http`
  instances at once is not supported. Graceful shutdown (`Ctrl+C`) removes the
  file automatically; a hard kill leaves a stale file that `--stop` cleans up
  on the next run. `test_smoke_http_server.py` still passes: it spawns `--http`
  as a subprocess and stops it with `proc.terminate()`, not `--stop`, and the
  PID write can never take the server down.

## D-024 — Video-on-video overlay: new `overlay_video` tool (36 tools total)

- **Context:** `compose_media` can embed only *still images* over a video
  (its image-layer mode) plus mix audio tracks; there was no way to composite
  one video on top of another — the standard facecam / picture-in-picture
  case. A full timeline-based PiP redesign was out of scope (the timeline
  project, D-021/D-022, is the long-term compositing surface, but a single
  deterministic tool covers the everyday need without waiting on it).
- **Decision:** a dedicated `overlay_video` tool in
  `tools/overlay_video.py`, registered right after `compose_media` (module
  order in `server.py` unchanged for everything else; 36 tools total). It
  composites one video clip over another in a single FFmpeg render (one
  re-encode, so no cumulative generation loss): the overlay is trimmed to a
  window, scaled to an explicit pixel width or a fraction of the background
  width (aspect always preserved, default 30% width), placed at one of five
  named positions with a pixel margin (default `top-right`, 24 px), shown
  from `start_time` for `duration` seconds (clamped to the background's
  probed duration and to the overlay's own duration), with frame-rate
  conversion inserted when the two clips differ. `audio_mode` selects
  `background` (default: keep the background's track), `mix` (both tracks,
  the overlay's delayed to its entry time), `overlay` (only the overlay's
  track, which then requires an audio stream), or `none`. Validation keeps
  the project's bounded-error contract; default output is
  `<background stem>_overlay.mp4`; inputs resolve under `input/` or `output/`
  like every other tool (D-005, D-020). No new dependency — one more
  `filter_complex` graph built on the shared `common.py` helpers.
- **Consequences:** facecam-style PiP is available from any session without
  a timeline project; `compose_media` is untouched (stills + audio remain
  its job), so the two tools stay orthogonal. The overlay is a rectangular
  box with no masking or chroma keying — deliberate scope limit; those need
  a dedicated feature (or the timeline compositing surface) and are not
  claimed here. `tests/test_overlay_video.py` pins the filter graph for
  every position, sizing mode, timing window, audio mode, the frame-rate
  filter, the full error surface, and input immutability (D-004);
  `MCP_TOOLS.md`, `ARCHITECTURE.md`, the root `README.md`, and `USAGE.md`
  all list it and update the tool count to 36.

## D-025 — Eight additional video effects + expanded `combine_effects` (44 tools total)

- **Context:** the effect catalog (D-012's `effects.py`) covered color,
  volume, fade, scale, blur, sharpen — but not the everyday motion and
  framing effects: speed changes, rotation, mirroring, letterboxing,
  vignetting, white-balance (color temperature), loudness normalization, and
  echo. Each was a one-filter (or one-filter-plus-audio) job for FFmpeg, and
  the natural home for them is the existing `combine_effects` extension
  pattern rather than a new module.
- **Decision:** eight new tools in `tools/effects.py`, registered between
  `apply_sharpen` and `combine_effects` (44 tools total). All follow the
  established contract — bare-filename `output/` targets (D-003), path
  containment (D-005), bounded `is_error` validation messages (D-011),
  libx264 CRF 18 + AAC 192k re-encode (`_VIDEO_ARGS`/`_AUDIO_ARGS`),
  per-tool default output names (`<stem>_speed`, `_rotated`, `_flipped`,
  `_letterboxed`, `_vignette`, `_color_temp`, `_loudnorm`, `_echo`).
  - `set_speed(input, factor, output_name?)` — 0.1 <= factor <= 10; a
    factor within rounding of 1.0 adds no filters (passthrough); otherwise
    `setpts=PTS/<factor>` plus an `atempo` chain (FFmpeg caps one stage at
    2.0, so factors above 2.0 chain stages) when the input has an audio
    track. Returns `factor`.
  - `rotate_video(input, angle, output_name?)` — angle restricted to
    90/180/270, mapped to `transpose=1`, `transpose=2,transpose=2`,
    `transpose=3` respectively (arbitrary angles would need `rotate` with
    letterboxing; out of scope). Returns `angle`.
  - `flip_video(input, horizontal?, vertical?, output_name?)` — `hflip` /
    `vflip`; at least one direction required ("at least one of horizontal
    or vertical"). Returns both flags.
  - `letterbox_video(input, width?, height?, output_name?)` — adds black
    bars only: the target must be >= the source frame in the given
    dimension(s) ("only adds black bars"); a missing dimension is derived
    from the source aspect ratio (even-rounded), so `letterbox_video(inp,
    width=1280)` on a 16:9 source yields 1280x720; centered `pad` with
    black. Returns `frame: {width, height}`.
  - `apply_vignette(input, angle?, output_name?)` — `vignette=angle=<a>`,
    0 < a <= pi (default pi/5). Returns `angle`.
  - `apply_color_temperature(input, temperature?, output_name?)` —
    `colortemperature=temperature=<K>`, 1000–40000 K (default 6500
    neutral). Returns `temperature`.
  - `normalize_loudness(input, output_name?)` — `-af loudnorm -c:v copy`
    (single-pass EBU R128 loudness normalization; the video stream is
    copied, not re-encoded); refuses inputs without an audio track
    ("needs an audio track").
  - `add_echo(input, in_delay_ms?, decay?, out_delay_ms?, out_decay?,
    output_name?)` — `aecho=delays='<in>,<out>':decays='<in>,<out>'` using
    the named-option API (positional `aecho` args are ambiguous in newer
    FFmpeg); delays are 1–10000 ms integers, decays in (0, 1]; `-c:v copy`
    + AAC 192k; needs an audio track. Returns the four echo parameters.
  - `combine_effects` now accepts all eight as spec types — 14 types total
    (`color`, `fade`, `scale`, `volume`, `blur`, `sharpen`, `speed`,
    `rotate`, `flip`, `letterbox`, `vignette`, `colortemperature`,
    `loudnorm`, `echo`) — with unknown types rejected against the joined
    list; when no video filter applies (e.g. `volume`-only) the video
    stream is copied, and `loudnorm` / `echo` / `volume` raise
    `effects[i] (<kind>) needs an audio stream` on audio-less inputs.
    Spec types are normalized case-insensitively; alternative spellings
    map onto their canonical type via `_EFFECT_ALIASES` (e.g.
    `color_temperature` → `colortemperature`), so `effects_applied` always
    records the canonical name and both spellings are accepted.
  - Validation messages name the parameter and its bounds
    ("factor must be between 0.1 and 10", "angle must be one of 90, 180,
    270", "temperature must be between 1000 and 40000 kelvin", …); Pydantic
    lax coercion still converts numeric strings, so the custom validators
    only see the types they reject.
- **Consequences:** the everyday effect set is now one tool call away and
  fully combinable in one render (e.g. `speed` + `vignette` + `loudnorm`
  without intermediate files); `combine_effects` remains the single
  multi-effect entry point and its type list is the source of truth for
  what exists. Scope stays deliberate: no arbitrary-angle rotation, no
  two-pass loudnorm, no per-caption effects (reserved key, D-012) — each
  has a place in a later, dedicated decision. `tests/test_new_effects.py`
  pins validation bounds, no-audio rejections, no-overwrite behavior,
  per-tool return payloads, and the new `combine_effects` spec types —
  80/80, full suite 323 passed + 1 skipped. `MCP_TOOLS.md` and
  `ARCHITECTURE.md` are updated (tool tables, ordering, the 14-type list,
  the `effects.py` tree comment); root `PROJECT_STATUS.md`, `CHANGELOG.md`,
  and `TODO.md` carry the 44-tool count and the milestone entry.

## D-026 — Five more video effects: grain, tint, gamma, pixelate, reverse (49 tools total)

- **Context:** the D-025 effect catalog covered speed, framing, and audio
  shaping, but not a few everyday looks: film grain, whole-image tinting,
  gamma adjustment, a pixelated look, and playing a clip in reverse. Each
  is a single FFmpeg filter (`noise`, `colorize`, `lutyuv` expression
  lookups, a two-stage `scale`, `reverse`) and fits the established
  `combine_effects` extension pattern, so no new module is needed.
- **Decision:** five new tools in `tools/effects.py`, registered between
  `add_echo` and `combine_effects` (49 tools total). All follow the
  established contract — bare-filename `output/` targets (D-003), path
  containment (D-005), bounded `is_error` validation messages (D-011),
  libx264 CRF 18 + AAC 192k re-encode (`_VIDEO_ARGS`/`_AUDIO_ARGS`),
  per-tool default output names (`<stem>_grain`, `_tinted`, `_gamma`,
  `_pixelated`, `_reversed`).
  - `apply_film_grain(input, strength?, temporal?, output_name?)` —
    `noise=alls=<strength>:allf=t|u`; strength 1–100 (default 10),
    `temporal` boolean (default true → animated per-frame grain `t`,
    `false` → static `u`). Returns `strength`, `temporal`.
  - `apply_tint(input, hue?, saturation?, lightness?, output_name?)` —
    `colorize=hue=<h>:saturation=<s>:lightness=<l>` (hue 0–360 default 20,
    saturation 0–1 default 1, lightness 0–1 default 0.5). `colorize`
    requires FFmpeg ≥ 5.1. Returns the three parameters.
  - `apply_gamma(input, gamma?, red?, green?, blue?, output_name?)` —
    gamma via `lutyuv` expression lookups with the gamma filter's
    semantics (`out = in^gamma`; see the fix note below — the pinned FFmpeg
    build has no `gamma` filter):
    `lutyuv=y='255*pow(val/255,<r>)':u='255*pow(val/255,<g>)':v='255*pow(val/255,<b>)'`;
    base gamma 0.1–9.99 (default 1, neutral), each omitted channel falls
    back to the base. Always returns all four values with the channel
    defaults resolved.
  - `apply_pixelate(input, factor?, output_name?)` — factor integer 2–64
    (default 16); `scale` down to `max(2, dim/factor)` with
    `flags=neighbor`, then upscale back to the source dimensions with
    `flags=neighbor`; requires a video stream. Returns `factor`.
  - `reverse_video(input, output_name?)` — `-vf reverse`; when the input
    has an audio track, `-af areverse` is appended. Requires a video
    stream. The `reverse` filter buffers the whole clip in memory, so the
    tool is aimed at modest inputs; longer material should be reversed in
    segments (or via a timeline build).
  - `combine_effects` now accepts all five as spec types — 19 types total
    (`color`, `fade`, `scale`, `volume`, `blur`, `sharpen`, `speed`,
    `rotate`, `flip`, `letterbox`, `vignette`, `colortemperature`,
    `loudnorm`, `echo`, `grain`, `tint`, `gamma`, `pixelate`, `reverse`)
    — with unknown types rejected against the joined list; `pixelate` and
    `reverse` raise "needs a video stream" on video-less inputs, and a
    `reverse` entry also reverses the audio (`areverse`) when a track is
    present.
  - Validation messages name the parameter and its bounds ("strength must
    be between 1 and 100", "factor must be an integer between 2 and 64",
    …); Pydantic lax coercion still converts numeric strings, so the
    custom validators only see the types they reject (booleans are
    explicitly excluded from `pixelate`'s `factor`).
- **Consequences:** grain, tint, gamma, pixelation, and playback reversal
  are now one tool call away and fully combinable in one render (e.g.
  `tint` + `gamma` + `grain` for a stylized look, or `reverse` + `fade`
  for a rewind-out); `combine_effects` remains the single multi-effect
  entry point and its 19-type list is the source of truth. Scope stays
  deliberate: no grayscale, color-balance, curves, `asetrate` pitch, or
  `zoompan` — each has a place in a later, dedicated decision.
  `tests/test_new_effects.py` is extended (15 new standalone tests plus
  the `combine_effects` spec-type coverage for all five); verification run
  pending (user-side sandbox limitation — pytest's directory
  create/scan/remove operations are denied in the agent's sandbox, so the
  user runs the suite locally). `MCP_TOOLS.md` and `ARCHITECTURE.md` are
  updated (tool tables, ordering, the 19-type list, the `effects.py` tree
  comment); root `README.md`, `PROJECT_STATUS.md`, `CHANGELOG.md`, and
  `TODO.md` carry the 49-tool count and the milestone entry.
- **Fix (follow-up) — gamma implementation:** the pinned FFmpeg build
  (gyan.dev 2026, `S:\zelda\Documents\AI\ffmpeg\bin\`) has no `gamma`
  filter (`No such filter: 'gamma'`, error `3015096584`/`0xB3B6B908`), and
  no `curves` expression syntax (keypoint-only `curves`); `lutrgb`
  expression lookups were also broken in this build (non-monotonic
  mapping — `pow(val,2)` and `pow(val,4)` both yield 235 on gray 128).
  `apply_gamma` therefore emits `lutyuv` expression lookups with the gamma
  filter's semantics, `out = in^gamma` (red→y, green→u, blue→v plane
  order): `lutyuv=y='255*pow(val/255,<r>)':u='255*pow(val/255,<g>)':v='255*pow(val/255,<b>)'`,
  where `val` is the 0–255 plane value (`lutyuv`'s `val` domain is 0–255;
  `/255` normalizes and the leading `255*` scales back). Single quotes
  inside the filtergraph string are required (the expression contains a
  comma). Verified against the gamma definition: gray 126 probe gave
  γ=1→126, γ=0.5→179, γ=2→62 (≤2 LSB against `in^γ`), and a full render of
  a 2 s 320×240 clip at γ=0.6/0.8/0.8 raised YAVG 126.05→158.27 with
  exit 0 and both streams intact. Tool parameters, payload keys,
  validation ranges, and the `combine_effects` `gamma` spec are unchanged;
  the two exact-filter-string assertions in `tests/test_new_effects.py`
  (`test_gamma_explicit`, `test_combine_d026_types`) now expect the
  `lutyuv` form.

## D-027 — Source frames and timeline frames are separate clocks

- **Context:** clip lengths were counted in source frames but compared with
  `start_frame`, which is on the project's grid. Mixed frame rates gave wrong
  default placements, false overlaps, and missed overlaps. `source_in_frame`
  was not bounded, and audio-only clips had no length at all.
- **Decision:** refines D-022. `start_frame` and clip lengths are in project
  frames; `source_in_frame` (inclusive) and `source_out_frame` (exclusive) are
  in the source video's frames. `timing.py` holds the only conversion:
  `ceil(source seconds * project fps)` in exact `Fraction` arithmetic. Add,
  update, deep validation, v1 migration, and build all use it.
  - The exclusive source bound is `round(duration * source fps)`. Trims
    outside it, or without a known fps and duration, are rejected.
  - Probes and new clip snapshots gain `fps_rational` (`"30000/1001"`); the
    numeric `fps` is unchanged. Older snapshots fall back to `fps`.
  - Audio-only clips are placed by duration and reject source trims.
  - The document format stays v2 and stored placements are never moved: a
    start chosen by the user cannot be told apart from one computed wrongly.
- **Consequences:** older projects may show gaps, or newly reported overlaps
  and trim errors that block a build until the clip is updated. The source
  bound is an estimate for VFR media and files with audio tails. Builds still
  concatenate clips; honoring placement is the compositor's job.

## D-028 — The spotlight effect is one tool, zoomed with `perspective`

- **Context:** highlighting a detail takes a freeze, a mask, two zooms and an
  audio gap. Coordinating those as separate tools would leave the timing to
  the agent. D-026 deferred `zoompan` to a later decision.
- **Decision:** `spotlight_video` renders the complete effect, including the
  return to playback, in one FFmpeg call. It zooms with `perspective`
  (evaluated per frame), not `zoompan`: `zoompan` rounds the crop to whole
  pixels, measured at up to 0.75 px of error per frame in a slow zoom, where
  `perspective` had none. Cuts are made on whole frames, and geometry uses
  FFmpeg's `W`/`H` so rotated files work.
- **Consequences:** needs an FFmpeg build with the GPL `perspective` filter
  (the pinned full build qualifies). There is no general keyframe or
  animation framework, and the tool is not available inside
  `combine_effects` or timeline projects.

## D-029 — An installable package, with its files in a folder of the user

- **Context:** D-009 needs a checkout and an environment made by hand. An
  installed package sits in a folder that updates replace, so footage and
  renders cannot live next to the code.
- **Decision:** `pyproject.toml` at the repo root builds the package
  `syntframe` from `video-editor/src`, with the command `syntframe`. The
  project root is `VIDEO_EDITOR_PROJECT` (or `--project`) when set,
  `video-editor/` in a checkout, and `~/SyntFrame` otherwise. A checkout is
  recognised by its `run_server.py`.
- **Consequences:** existing setups keep their folder. The import name stays
  `video_editor`. Path containment (D-005) is unchanged and applies to the
  chosen folder. FFmpeg still has to be installed separately.

## D-030 — FFmpeg is downloaded only when someone asks for it

- **Context:** FFmpeg is the largest manual step of an install. A download at
  first use would run a large program nobody agreed to, and could outlast the
  time a host waits for a server to start.
- **Decision:** `--install-ffmpeg` downloads one fixed BtbN GPL build per
  system (Windows and Linux, x64 and arm64), checks its SHA256, tries it, and
  puts it in the user's data folder. That is outside the project folder, so
  tools cannot write to it. It extends D-008: env vars → `PATH` → this build.
- **Consequences:** the build has to be renewed within two years, when BtbN
  removes it. macOS has no such build and keeps Homebrew. SyntFrame does not
  distribute FFmpeg itself; its licence is kept next to the programs.
