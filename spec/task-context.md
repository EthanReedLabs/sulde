# Task context v1

## Affected behavior diagnosis

`query diagnosis --root <project> --input-json '{"paths":["src/client.py"]}'`
uses the same CLI/MCP envelope and bounded readers. `symbols` can seed discovery
instead; empty seeds return `needs_location`, not a project-wide clean verdict.
This query is read-only, needs no graph, Git, KB, task registration or installation
receipt, and does not invoke the project, a test, a model or a retry.

The new projection is `sulde-diagnostic-chain-v1`. It reads at most 48 current
files (128 KiB each, within the shared 500 ms / 8 MiB budget), prioritizes supplied
paths, and expands at most two file-level name-candidate hops. Python uses stdlib
AST; the existing optional pinned language adapters supply declaration/call
locations for their supported languages. Other languages and diagnostic cues
outside Python use **lexical hints**, which may include comments or strings.
Aliases, receiver types, runtime dispatch and cross-project endpoints remain
unresolved. No graph/type/whole-program completeness is claimed. Discovery honors
Git ignore rules when Git is available; non-Git discovery uses existing safe
inventory exclusions. Unsupported suffixes can still be explicitly requested.

Explicit seeds are safely read **before** optional discovery. Discovery receives
at most half the remaining target allowance per pass; reaching that local limit
does not reset or exhaust the shared budget. Source reads reserve bytes and path
slots for revalidation plus the existing bounded Git probes. Default budgets and
other context consumers are unchanged. If discovery is incomplete/unavailable,
only revalidated seed questions are published: `inventory_complete=false`, no
relations, and an explicit unknown membership/caller boundary. Symbol-only lookup
may locate seeds in its bounded discovered subset; absence means `needs_location`,
not proof of no callers. `omitted_paths` counts known omissions, not unseen files.

When membership is incomplete, a symbol already located in explicit sources does
not trigger extra parsing; unresolved symbol seeds still get bounded lookup.
For mixed seeds, `located` may refer only to explicit sources, not every requested
symbol; a symbol-only query with no located seeds returns `needs_location`.
Optional syntax expansion stops between files after half the remaining time,
leaving time for source rereads/publication within the **same** deadline. Complete
directory inventory is not complete syntax/consumer coverage. This is cooperative
allocation, not an I/O timeout guarantee: one blocking read/parser or a slow
revalidation can still exhaust the hard deadline and suppress publication.

Questions relate source cues to configuration propagation, data boundaries,
recovery ownership, result consumption and cleanup. Each has relative locations,
full file digests and an evidence level, with `assessment=unverified`. Neither a
question nor its absence establishes a bug or success. Re-read decisive source:
a valid default or centralized recovery may answer/dismiss a question without a
code change. A truncated inventory, parse error, absent file or unresolved edge
must not be represented as "no consumers". Source/membership changes during a
query discard its questions/relations when membership was observed completely;
incomplete membership is unknown, never a stability claim. Changes to a read
source still discard the projection even with partial discovery. Deadline,
cancellation and actual shared-capacity failure suppress publication.

No new persistent cache or ledger is created. The derived projection reuses safe
source readers and language adapters; it does not upgrade D02's cached syntax to
semantic truth. `observation_id` binds physical workspace, optional task binding,
seeds, relevant sources, relations, capability and limitations. Supplying
`previous_observation_id` reports whether that projection changed; unchanged
evidence can be reused, not repeatedly investigated. It is not authority or a
shared cross-session completion key. Current-source queries reject `revision`;
use an isolated checkout for a baseline. No hidden reasoning, prompt, literal
values, source bodies or absolute project paths are persisted or returned.

Prompt-time repair guidance asks the Agent to obtain this projection **before the
first edit**, inspect relevant callers/results/recovery, then revisit only at
logical change/closeout boundaries or new evidence. Ordinary tool Hooks do not
run the query. PreToolUse is too late to prove pre-edit reasoning. The Agent
adopts relevant findings into existing D03 task prose/requirements, uses D04
checkpoints and D07 case evidence, and reports D05 coverage limits; D06 may help
with a specific uncertainty. No new mandatory record, all-eight checklist or
execution veto. Delivery, protocol tests and actual Agent adherence are separate.

## Source location and optional cache

`engineering_entry.py query context --root <project> --input-json <parameters>`
accepts canonical relative `paths`, literal `symbols`, and optional task `binding`.
Without a binding it is ephemeral. It parses Python AST and JSON keys and reuses
the pinned optional language syntax adapters. Missing adapters remain explicitly
lexical; parser timeouts are unavailable, not success cache entries. It never
imports project modules, runs language servers or starts a model.

Explicit sources are read before optional inventory. Each inventory pass uses a
local portion of remaining target capacity; it never resets the shared deadline.
Bounded `relations` cite current source location/digest, optional target digest,
extractor and generator identity. `resolved=false` retains static inference limits.
The neighbourhood is rebuilt from currently valid entries; unchanged entries can
be reused, while edits/deletions invalidate related candidates. `unknowns` and
`continuation` describe incomplete discovery, never complete semantic coverage.

Source hashes use complete bytes, not timestamps or object-ID ordering. A bounded
directory inventory records membership, including untracked files; missing,
renamed and unreadable sources are explicit. Hidden secrets, generated directories
and symlinks are excluded. Limits are shared with the entry: 200 paths, 20 snippets,
8 MiB and 1,000 directory entries. Large or unresolved inputs remain partial.

Optional `graph`/`fingerprints` paths accept Understand 1.0.0 only when their Git
baseline matches the explicit `baseline` and each referenced file's full content
digest matches. Graph edges are inference; summaries are not authoritative. No
graph creation/refresh is implicit. A stale/missing graph leaves direct source
location usable.

Queries do not create directories, locks, bytecode, counters or cleanup artifacts.
Internal Git reads disable fsmonitor with a process-local configuration override
and suppress lazy promisor fetching. Missing local objects degrade observation;
they never authorize a transport. Existing diff reads disable external diff and
textconv. These settings do not edit user configuration or govern ordinary Git
commands. Git too old to accept the observation options can only degrade locally.
Explicit `record context-refresh` stores indexes, not source text, under Sulde's
neutral cache root, project and physical-workspace separated. Optional `revision`
selects an exact Git commit's immutable blob index in `baseline-<oid>`; without it
the index belongs to `overlay-<physical-workspace-key>`. It rechecks content,
membership and its prior pointer under a nonblocking writer lock. Immutable objects
and a CAS pointer prevent a late writer replacing a newer index. This is optimistic
read-set validation, not a filesystem snapshot or an execution authorization.
30-day TTL, parser/Python-minor digest, full source hashes and membership govern
reuse. Errors are not success caches; disk/lock/capacity failures only lose caching.
Each object is at most 8 MiB; the whole project's soft limit is 64 MiB, including
other overlays, baselines and quarantines. A project capacity lock coordinates
writers; the store guard also coordinates reference publication with retention.
Current references are published before the new pointer and narrowed afterwards.
Git inventories use Git's own ignore rules; explicit paths remain bounded by the
secret/symlink rules. Optional graph hints span at most one observed edge in this
version (below the two-hop ceiling), not a transitive semantic proof. Large indexes
truncate explicitly to leave space in the shared 64 KiB response envelope.
