# Engineering cache maintenance

This optional observer is not execution authority. With no configured stores it
creates nothing. LIFE only creates a **dry-run plan**, even with `--run` or
`--engineering-retry-request`. These options never authorize deletion.

## Eligibility and recovery

Only `context_index` from the built-in `task_context` producer is supported.
New context sidecars contain a `sulde-context-rebuild-v1` recipe. A recipe is
local private data (0600), not a proof: the checker validates its binding against
the actual store location and independently rebuilds the exact payload, using
readable sources, the exact revision if specified, and the current known parser.
It does not reuse the disposable index to prove itself. Both version fields are
full SHA-256 strings. Unknown versions, legacy sidecars without recipes, missing
sources, partial scans and unsupported kinds remain protected, without backfill.

The plan includes bounded reason counts and exact recipe/manifest/payload hashes.
TTL remains 30 days. Quarantine rechecks the plan under the producer's store guard;
readback and reclaim independently repeat reconstruction and reference checks.
Reclaim requires verified readback and 7 days in quarantine. A recipe in the plan
allows rechecking a partially reclaimed object without treating a tombstone as
proof. Restore preserves exact-byte/no-overwrite checks but does not require lost
sources to become readable first. Pre-repair plans can be restored, not reclaimed.

The source observation is optimistic, not a transaction over arbitrary project
editors. Producers and retention share the cache/reference guard; project sources
can still change immediately after a read. No claim of cross-filesystem atomicity.
Each plan/transition is bounded to 250 objects and 5 seconds; reconstruction memo
is local to that invocation. A larger inventory uses the existing cursor protocol.

## Scheduling

### Opt-in project discovery

`engineering_maintenance_policy.py enable --project-root <canonical-checkout>`
registers one explicit project, its Git common directory/physical identity and
the current Sulde cache root. This writes only private maintenance configuration;
it does not create caches or alter a LaunchAgent. `disable` preserves the policy
identity and existing store retry budgets; `status` is read-only; `run` persists
only the normal dry-run scheduling state. Registration is not business authority.

Without explicit `--engineering-derived-store` arguments, LIFE consumes this
optional policy. Discovery opens only that project's existing
`cache/engineering/context-v1/<project-key-hash>` namespace, never other projects
or knowledge stores. Missing/half-published caches yield `waiting_for_data` with
no planner invocation or new schedule. Invalid scope, symlinks, identity drift or
capacity overflow are reported, not silently interpreted as an empty inventory.
Source reconstruction is restricted to the registered primary checkout and its
repository-local worktrees with the same Git common directory. Foreign sources
remain protected, even if a sidecar claims the registered project key.
Inherited Git identity overrides are rejected instead of being accepted as
project proof. Policy reads are bounded and nonblocking, including nonregular
files; pointer-content failures belong to the per-store queue, not discovery.

On macOS, new v2 registrations bind each directory's file ID to its
descriptor-observed volume UUID. A remount's changed device number alone is
not drift; a different volume or file ID still is. Other platforms retain the
strict v1 physical binding; native cross-platform stable-volume acceptance is
not implied. A v1 mismatch never auto-upgrades by matching path or inode.
`status` reports `project_identity_drift` and `recovery_action=rebind`.

The Agent can prepare a same-project `rebind --project-root <canonical-checkout>`
plan without writing files. After the concrete configuration change is authorized,
`--apply --expected-policy-sha256 <old> --expected-candidate-sha256 <new>`
compares both reviewed identities, rechecks under the configuration lock, saves
the previous policy privately, and independently reads the new policy back.
Different project/cache scope, stale plans, unreadable/corrupt originals and
identity changes during apply are errors. The enabled/disabled flag and per-store
retry budget are preserved; rebind never creates, moves or deletes cache content.
The Agent supplies the digests from the plan; no manual copying is required.

Existing LIFE wakeups are reused; the current six-hour wakeup processes at most
one due store. Successful per-store plans become due after 24 hours. This is a
bounded queue, not a guarantee to process all 32 stores every day. No new daemon,
task hot-path scan, automatic deletion or model call is introduced. Concurrent
configuration changes and planning share the existing maintenance-only lock.

`engineering-maintenance.json` v2 contains at most 32 store slots (64 KiB input
bound). Each slot has its own cursor, next due time and failure budget. The
schedule-local nonblocking lock never guards ordinary Agent work. An attempt is
persistently reserved before starting the planner, including interrupted runs.

Initial attempt + at most two retries: one hour after the initial failure, then
one day after the first retry. A third failure exhausts that input. Later calls
report `retry_exhausted` without invoking the planner. One failing/exhausted store
does not prevent another due store from progressing. One planner per call.

A changed readable reference/pointer or stable store identity permits a
fresh bounded budget; unreadable observations are not repair evidence. This is
not a full source fingerprint. Directory timestamps and same-byte atomic rewrites
cannot reset it. For other repairs, an Agent may explicitly use
`life-cycle.py --run --engineering-derived-store <exact-store>
--engineering-retry-request <new-stable-id>`. This remains a dry run. The last
eight distinct explicit request hashes are retained per store; repeated identities
never reset again. A ninth identity needs explicit schedule migration rather than
automatic identity eviction. Old store slots are not removed/re-added to reset
their budget; exceeding 32 tracked stores reports capacity instead.

v1 migrates only with a provable matching inventory. Its cursor and source-state
digest are preserved; its saturated failure counter migrates to exhausted. Unknown
or corrupt schedules are reported without replacing their bytes. Typed stale
inventory cursors are reset with backoff; arbitrary malformed cursors are not.
All persisted slot input/request hashes are validated before selection or writing.
Readonly calls with an existing schedule only project its due/exhausted state;
they do not call the planner, consume a retry request or reopen a repaired budget.
A first readonly diagnostic without a schedule/request remains an unscheduled
dry-run preview (`schedule_persisted=false`), not a dispatched scheduler attempt.

Authoritative logs, execution facts, unresolved issues, verified aggregates and
pending knowledge candidates are never targets. Production enablement, Windows
validation and release installation are separate from isolated code acceptance.
