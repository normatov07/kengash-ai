# store

## Purpose

Everything under `~/.kengash`: paths, atomic writes, frontmatter documents, ids, locks, the registry, `.kengash` links, seeding, and the store's own git history.

## Interface

- `StorePaths.harvest`, `harvest_cursors`; `runtime.harvest_entries`, `save_harvest`, `drop_harvest`, `load_harvest_cursors`, `save_harvest_cursors` (SP18).
- `StorePaths.default()` and `ProjectPaths`: the layout of system spec §4.1, plus `StorePaths.slots`, `claims`, `trust`, `flags`, `workers`, `ticket_states`, `conductors`, `loops` and `logs` under `runtime/`, and `worktrees` with `worktree(slug, id)` (`worktrees/<slug>/kg-<id>`, or a ticket's existing 0.1.0 `hrn-<id>`); `KENGASH_HOME` (then 0.1.0's `HARNESS_HOME`) overrides `~/.kengash`.
- `seed.ensure_store`, `seed.ensure_project`: create folders and copy default files only when missing; role skills are not seeded since SP10 (built-in ones always load from the package); `seed.link_memory(paths, project)` points a project's `memory` at `../../memory`, replacing a missing or stale link but never a real file or folder.
- `documents`: `load_plan`, `load_ticket` (each parsed once per file content and returned as a copy, SP7), `load_any`, `save_plan`, `save_ticket` (a ticket lands in the folder its status names), `save_any`, `find_ticket`, `iter_documents`, `check_document`.
- `frontmatter.parse`, `frontmatter.split_frontmatter` (mapping and the text after it), `frontmatter.render`, `files.atomic_write`, `ids.new_id`, `locks.locked`, `yamlio.load_yaml` (a per-thread YAML 1.2 safe loader, C-accelerated by `ruamel.yaml.clib`), `yamlio.dump_yaml`. `memo.Memo` (thread-safe LRU, `get_or_make`) and `memo.digest` key parse caches by file content, never by stat: an in-place rewrite within one timestamp tick keeps size and inode.
- `yamledit.set_key(text, key, value, source=)`: one dotted key set (None removes it) with every other line byte-identical; the longest dotted prefix present wins at each mapping; a one-line scalar is swapped in place, anything else rewrites the nearest block-mapping entry on one line in flow style (the spacing after its key and its trailing comment kept); a removal that empties a block drops the block. Every line it writes ends as the text's first line does, so a CRLF file stays CRLF (an unterminated last line stays unterminated). `yamledit.flow(value)`: one-line flow YAML, quoting strings that would not read back as themselves.
- `frontmatter.read_sections`: `## ` sections typed by an agent; unknown or repeated headings and text before the first heading are refused, and ``` fences are respected.
- `registry`: `load_registry`, `save_registry`, `slugify`, `unique_slug`, `slug_for_path`.
- `links`: `link_state`, `state_of` (any folder link, e.g. a project's `memory`), `obstruction`, `make_link`, `ensure_excluded`, `is_excluded`.
- `redact.redact`: masks private keys, API tokens and the values assigned to names ending in `password`, `secret`, `token` or `api_key` (also `access_key`, `secret_key`, `private_key`), in any form: `DB_PASSWORD=…`, `token: …`, `"api_key": "…"`; quoted values are masked whole. Applied before anything reaches the journal or memory.
- `seed.package_default(name)`: a default file's text from the package.
- `runtime`: `load_slots`/`save_slots` (`runtime/slots.json`), `load_claims`/`save_claims` (`runtime/claims.json`), `load_trust`/`save_trust` (`runtime/trust.json`), worker records (`load_worker`, `load_workers`, `save_worker`, `drop_worker`, `beat`, `set_worker_step`; thread-safe within a process), ticket state (`load_ticket_state`, `save_ticket_state`, `drop_ticket_state`), park requests (`set_park`, `park_requested`: `flags/park-<id>`), `save_ping`, `load_cursor`/`save_cursor`, loop leases (`load_lease`, `load_leases`, `save_lease`, `drop_lease`: `runtime/loops/<pid>.json`), `pause_state` → `Pause(everything, projects)` and `set_pause(paths, slug or None, on=)` (`runtime/flags/`); a damaged file raises an error naming it. Each file is read once, so one that goes between a check and the read reads as missing; the folder listings (`load_workers`, `load_holds`, `load_leases`, `load_pings`) skip a member that is gone, cut short or damaged.
- `storegit.commit_store`: commits every change as `kengash`, never with the user's identity, hooks or signing.

## Invariants

- Only kengash writes here; every write is a temp file, fsync and rename inside the real directory.
- A status move renames the file first and then rewrites it, so a crash leaves exactly one copy.
- `runtime/` and `worktrees/` stay out of the store's git.
- A content line that reads as a known `## ` heading is written with an extra leading backslash.
- Short ids never read as YAML numbers, so agents can list them unquoted.

## Changes

- 2026-12-06: runtime files are read once (`_read`), and the folder listings skip a member that vanished or was cut short instead of raising, which crashed `wait`, `ps`, `next` and `status` mid-poll; `drop_hold` says whether there was a hold (SP23 final review I8, R25).
- 2026-12-04: `ProjectPaths.threads` and `thread(id)` (`threads/<id>.jsonl`, versioned with the store); `store.threads.read` (skips a cut or foreign line) and `append` (fsync, caller holds the project lock); `StorePaths.holds` and `runtime.load_hold`, `load_holds`, `save_hold`, `drop_hold` (`runtime/holds/<ticket>.json`, mode 0600) (SP23); `append` ends a crash-cut last line first, and a damaged hold file reads as no hold.
- 2026-11-09: the seeded SETTINGS.md: `project.generate_cmd`, `project.commands`, `merge.conflict_turns`, `tokens.per_ticket_max: 3000000` (SP19).
- 2026-11-09: harvest spool and cursors under runtime/ (SP18).
- 2026-11-08: the seeded SETTINGS.md names `steering`, `paths`, `context.max_kib`, `checks.parallel`, `plan.max_files`, `review.block_on`, `loop_relay`, and runs the code reviewer on Sonnet with Opus for `critical`; `StorePaths.relay`, `runtime.load_relay` and `save_relay` (`runtime/relay.json`) (SP17).
- 2026-11-07: the seeded SETTINGS.md sets `merge.mode: auto` (SP16).
- 2026-11-07: the seeded SETTINGS.md names `checks.turns: 2` (SP15).
- 2026-11-07: `StorePaths.viewers`; `runtime.load_viewer` (None when missing or damaged), `save_viewer`, `drop_viewer`; the seeded SETTINGS.md gains `watch.tabs`, `watch.terminal`, `watch.notify` (SP13 M1).
- 2026-11-06 (SP12 minors): `yamledit.rename_key` renames a top-level key on its own line, keeping its value and comment.
- 2026-11-06: the seeded SETTINGS.md: `tokens.per_ticket_max: 1000000`, the doc-writer with `fallback: [claude/sonnet]` (SP12 M3).
- 2026-11-06: the seeded SETTINGS.md names `fallback_on_error` (SP12 M1).
- 2026-11-06: `load_leases` and `load_lease` skip a lease file they cannot read (damaged or newer), so it blocks no loop command (SP11 review).
- 2026-11-06: `StorePaths.loops` and the loop lease files; the seeded SETTINGS.md gains `loop_start: ask` (SP11 M1).
- 2026-10-30: `ensure_store` no longer seeds `defaults/roles/` (SP10 M2).
- 2026-10-30: `defaults/SETTINGS.md` explains `routing` in a comment (SP10 M2).
- 2026-10-26: the seeded MEMORY.md, DECISIONS.md and SETTINGS.md name `kengash` (SP8).
- 2026-10-26: `StorePaths.worktree` is `worktrees/<slug>/kg-<id>`, or the ticket's existing 0.1.0 `hrn-<id>` folder (SP8).
- 2026-10-26: the repo link is `.kengash` (`links.LINK`, exclude `/.kengash`); `links.real_folder` finds a real `.kengash/` or 0.1.0 `.harness/`; `links.legacy_link` names a 0.1.0 `.harness` symlink to the same project (SP8).
- 2026-10-26: the store is `~/.kengash` (`KENGASH_HOME`, then `HARNESS_HOME`; `kengash_home()`); `migrate.legacy_home()` moves a plain `~/.harness` there once and leaves `~/.harness` linking to it, never merging two real folders or moving a custom location (SP8).
- 2026-10-26: the package is `kengash_ai` (the app is Kengash AI, distributed as `kengash-ai`; SP7 spec decision 16).
- 2026-10-26: defaults `sessions.per_provider` drops gemini (SP7).
- 2026-10-26: defaults SETTINGS.md documents `logs.keep_days` (SP7).
- 2026-10-26: `memo` parse caches; cached document loads; C-accelerated safe YAML (SP7).
- 2026-10-24: `yamledit` keeps a CRLF file's line ending on every line it writes.
- 2026-10-23: `yamledit` (SP5 M2 settings writes).
- 2026-10-23: `links.state_of` (any folder link), `seed.link_memory` (system spec §4.2).
- 2026-10-23: `runtime.load_pings`; `runtime/ui.json` (`load_ui`, `save_ui` at mode 0600, `drop_ui`) (SP5 M1).
- 2026-12-04: the seeded `providers.claude` line sets `permission: auto` (SP22).
- 2026-12-04: the seed's `simple` and `standard` workflows are `[implement, review_code]`; `skill.max_lines: 150`, `skill.max_words: 1200` (SP22).
- 2026-12-04: the seed sets `loop_at_cap: escalate` in place of `loop_ask_at_cap` (SP22).
