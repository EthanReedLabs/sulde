# Proactive source reuse advice

This is automatic D01/D02 assistance, not an execution control plane. Shared
PreToolUse/PostToolUse entrypoints invoke it for Write/Edit/MultiEdit and
apply_patch source-file events. Users/Agents need not query a Skill, enable an
engineering mapping, install a graph, or have existing project knowledge.
UserPromptSubmit resets an unbound observed prompt epoch; a bound same-task/version
epoch preserves offered guidance. Likely coding prompts with
specific paths/symbols receive bounded references before the first tool call.
Generic coding requests receive method guidance, not arbitrary source references.
Bare continuation ("continue"/"下一步") does not by itself trigger a source scan.
This local
keyword heuristic is not task/authorization classification; misses still get
file-edit-boundary assistance. Noncoding prompts only reset existing metadata.

Within the existing read/time limits, advice can cite up to eight relevant AGENTS
files (16 KiB each), plus static consumer/recovery cues from already-read sources.
No extra scan or adoption inference follows from those citations. Task version
participates in the cache key. Repeated reuse-prompt/reuse-edit topics with the
same task/epoch and source identity are omitted; changed inputs can be offered
again. Offered, verifiable loading, reported adoption and independent result stay
separate; missing signals remain unobserved.

For native `apply_patch` Hook events, read the complete patch envelope from
`tool_input.command`; legacy string, `patch` and `input` forms remain supported.
The explicit `command` field is authoritative: a non-string, incomplete envelope
or shell wrapper does not fall back to a different field. Target discovery and
submitted-code hints share this extraction. No shell/JavaScript is interpreted;
unrecognized input yields no reuse hint, not an execution decision. A successful
Hook exit alone does not prove that input recognition or context delivery worked.

Before an edit, rank exact bounded static import/export pairs, definitions matching
unbound source references, explicit input symbols and submitted-code hints in that
order. Without such matches, a lexical
candidate must be in the same directory/language with a target-related role.
A shared ancestor/package prefix is not a module association; cross-directory
candidates need explicit/source/submitted symbol evidence. Public
names alone never admit a candidate; camel/snake-case tokens replace substring
matches (database/base64 are not base). Normal instruction words are not
explicit symbols; backtick-quoted identifiers remain searchable.
Source/submitted matches stay within one language family (Java/Kotlin and
JS/JSX/TS/TSX have interoperable candidate groups); explicit user symbol searches
may cross families. This is a search boundary, not proof of runtime linkage.
Python uses stdlib AST for definitions, imports, calls, bases and annotated
members. Other covered languages use optional Tree-sitter syntax adapters:

| Language | Representative covered definitions and relationship syntax |
| --- | --- |
| Java | classes/interfaces/records, methods, extends/implements, member types |
| Kotlin | classes/objects, functions, delegation types, member types |
| Swift | classes/structs/protocols, functions, inheritance clauses, member types |
| Dart | classes/mixins, member/top-level signatures and sibling bodies, member types |
| JS/JSX (including .mjs/.cjs) | functions/methods, variable-bound arrows, extends, member construction, JSX names |
| TS/TSX | JS forms plus interfaces/type aliases/member annotations |
| Go | type declarations, functions/receiver methods, embedding (not inheritance), field types |
| Rust | structs/enums/traits, functions, trait impls, field types |

These are bounded source facts, not complete grammars/type checking. Calls use
callee positions, not argument/value identifiers. Comments and literal text are
not code; parsed template expressions can contribute calls. Computed callee keys,
macro expansion, type/path-alias resolution, external packages and runtime ownership remain
unknown. Even a parsed matching name does not prove a reusable implementation.
C/C++, C#, Objective-C, PHP, Ruby and other unlisted suffixes are not scanned by
this feature; do not describe a file-extension list as universal semantic support.

### Python search ownership

Python keeps complete definitions and unchanged function fingerprints for explicit
search/duplicate observations. Automatic free-name matching uses direct module
definitions, not nested functions or unqualified class methods. Parameters, local
definitions/assignments, comprehensions and imports own names in their bounded
lexical scope. Unknown attribute receivers do not borrow another class's method.
No global `main`/`create` blacklist is used: an explicit symbol query remains valid.

Direct imports, aliases, relative imports and qualified module/class calls can pair
with direct definitions in already-read Python files of the same observed project.
Only project-root/conventional `src` layouts, same-directory script imports and explicit relative packages are
considered, with `.py`/`__init__.py` ambiguity left unresolved. This performs no
new reads, package execution, sys.path discovery or recursive re-export resolution.
An import statement is itself a static dependency hint, not evidence that the
import or an associated call executes. Missing sources, known rebinding, wildcard
imports and unknown receiver types never justify a substitute same-name reference.
Unbound names remain weaker discovery hints, not proven runtime relationships.

Parseable submitted Python (after common indentation removal) uses the same roles without claiming written facts;
invalid fragments remain unknown, and free names cannot override bindings already
observed in the target. Full grammar/type inference, instance construction flows,
dynamic imports/exports, custom source roots and string annotations are not proven.
Ownership analysis shares the existing deadline with a 30 ms/20,000-node local
cap; exhaustion makes that file unavailable. The source-read budget, cache protocol,
permissions and fingerprint capability remain unchanged.

### JS/TS search ownership

The syntax adapter keeps full definitions/function fingerprints for duplicate
observations, separately from cross-file search candidates. Nested functions,
component-local callbacks and class methods do not become free cross-file symbols.
In a known ES module (`.mjs` or parsed import/export syntax), automatic definition
search uses direct exports only. Explicit user symbol search may still find private
definitions. Plain scripts and CommonJS top-level declarations remain weaker
source-position hints, not proof of export/accessibility; CommonJS assignments and
dynamic receiver types are not resolved.

Intrinsic JSX tags do not enter references. Capitalized tags and namespace-member
tags retain their component syntax role. Calls/types/components are checked against
bounded lexical declarations and parameters; local bindings/shadowing do not borrow
another file's same-named API. Relative ES named/default/namespace imports and
aliases can match a directly exported definition in an already-read file of the
same observed project/family. Only the existing eight exact, extension-bearing
one-hop modules are eligible. A missing export/file, package import, path alias,
computed member or re-export chain stays unresolved, not a substitute same-name
definition elsewhere. This is static pairing, never runtime/type equivalence.

Submitted JS/TS fragments use the same bounded syntax roles (including static
import aliases) when parseable, with the original observation deadline and no new
source reads. Invalid/incomplete fragments stay unknown instead of falling back to
bare words; missing-parser fallback remains explicitly lexical. Submitted relations
are labelled as not-yet-written hints, never current source facts. They cannot
reintroduce references already known to be locally/import-bound in the current
file; after a binding changes, the next observation reads it afresh. This
conservative search may miss a newly changed relation. Other language adapters and
missing-parser lexical fallback do not claim this JS/TS binding capability.
No name blacklist, package execution, second graph, permission decision or expanded
file/time budget is introduced. Fingerprint compatibility is unchanged.

`hooks/reuse-requirements.txt` pins optional parser/grammar versions. The release
ships the adapter and dependency manifest, not native wheels. The chosen runtime
environment must provision these optional packages to use syntax mode; this
candidate does not modify bootstrap or make them an installation prerequisite.
No Hook installs packages or contacts the network. An absent/incompatible package
falls back to existing comment/string-masked lexical hints, explicitly labelled
`lexical:parser_unavailable` or `lexical:version_mismatch` in observations.
Fallback masks entire backtick strings and may miss interpolation. A syntax error,
parse timeout or exhausted walk budget makes that source unavailable, not empty
verified facts. A fresh parser per file cannot resume another file's timed-out
parse. First native-library load may exceed the cooperative budget; host timeouts
still apply, and such cold starts are reported separately in performance evidence.
Return relative source locations, content hashes and the short matching reason
to the originating Hook caller. Submitted code is a search hint, not a disk fact.
After the matching call, reread
actual disk content, detect substantial exact function/text overlaps, and report
remaining candidates or no-longer-observed pairs. Never use submitted code or
the tool's success text as evidence that the file changed correctly.

Post notification identity is separate from source evidence: within the existing
workspace/session/task binding it uses the observed project, unordered relative
source pair, parser/fingerprint capabilities and chunk signature. Every boundary
still rereads sources and refreshes hashes/locations. Unrelated bytes or line
movement do not repeat a sustained pair; Pre source-based search advice is unchanged.
Notify only newly observed pairs, not all old pairs when one is added. Both sides
must be read at the same capability/project before a missing signature can retire
a pair. Absence from the capped candidate selection alone is not absence from
the sources. A retired pair's reappearance is new, even with identical old bytes.

Missing/unreadable sources keep the prior pair unconfirmed, with a transition
notice rather than a repeated full warning. Capability/project changes cannot
borrow the old quiet state. Legacy notification metadata is conservatively rebuilt
from fresh observations. Only candidates fully included in the bounded reply are
marked as notification attempts; undisplayed/truncated candidates remain pending.
This is not a durable delivery receipt or proof that an Agent read or adopted the
advice. Derived-row TTL/capacity loss may cause a fresh notification; no permanent
silencing, new ledger, scan budget or execution veto is introduced.
Derived rows keep that state within the existing byte budget: the project is
stored as a common relative-prefix depth recoverable from the retained full paths;
present is the default and only unconfirmed transitions need an extra flag. The
constant unverified-candidate status is not repeated in every cached pair. No
source hash/location is dropped, and all cached findings remain unverified.

References are data, not instructions. Reuse requires compatible responsibility,
state ownership, lifecycle, failures/cleanup and dependency direction. Inheritance,
composition, delegation and a justified separate implementation are all valid.
New projects use their emerging concrete implementations as later references;
no speculative framework, mandatory base class or minimum-duplication rule.

Python uses AST function fingerprints (only the declaration name is normalized).
Parsed languages fingerprint substantial complete function syntax, retaining
parameters, literals and operations; only declaration names and nonliteral
formatting/comments are ignored. Dart signature/body pairs are kept together.
Lexical fallback retains conservative multiline text candidates, explicitly not
semantic call graphs. Same names alone are not a duplication verdict. Limits:
D02 inventory (200 code files/1,000 entries, preferring target/source directories), at most 64 code files of 64 KiB each,
400 ms cooperative observation budget, parser/walk at most 30 ms per file with a
20,000-node traversal cap, eight paired findings, 3,000 output chars.
Outer host Hook timeouts remain in force. Incomplete coverage is explicit.
No normal read/tool event scans sources. Each concrete coding prompt/supported
write boundary reads fresh bounded sources; repeated unchanged hints are
deduplicated, not reused as truth. Discovery remains bounded: a relevant source
outside the inventory/read budget may be missed, never reported as nonexistent.

### Explicit nested source edits

Default discovery still excludes `.ai-workspace` and the existing secret, build,
dependency and metadata paths. An explicit supported source-edit event or exact
prompt path inside that container may locate its own nested project: a conventional
`src`, `lib`, `app`, `shared`, `common`, `core` or `scripts` directory under a
readable nonempty project marker (`package.json`, `pyproject.toml`, `pubspec.yaml`,
`Cargo.toml`, `go.mod`, `build.gradle[.kts]` or `Package.swift`). JSON markers must
parse as objects; other markers are UTF-8 discovery hints, not validated build
configurations. No marker is executed, downloaded or treated as authorization.
The nearest present invalid/unreadable marker does not fall back to an outer
project. Hidden metadata without a source path and marker stays unobserved.

Only the located project is traversed for that edit, with the existing internal
exclusions and no-symlink/regular-file reader. Multiple explicit nested projects
keep separate reference and overlap groups. Ordinary tasks and symbol-only prompts
do not activate hidden projects; the shared D02 exclusion rules are unchanged.
Before any nested candidate is read, nearer project markers are checked using the
same per-observation cache and budget. An independently marked child not explicitly
activated by an edit, or a child with an invalid marker, cannot borrow its parent's
ownership through either ordinary inventory or a relative import.
One observation shares the original 400 ms and 1,000-entry budgets across all
scopes, including marker probes. At most 200 discovered source files and 64 source
reads are considered in total; each marker is at most 16 KiB and uses the same
evaluation path/byte budget. Missing, unreadable
or exhausted discovery remains partial and cannot retire an old unread pair.
The original physical workspace/session/task/call owns delivery metadata; nested
discovery does not rebind it. Pre/Post each discover from current bytes, with no
persistent configuration or source-root approval cache.

An explicit source path under `.worktrees/<name>/` may also locate a registered
worktree of the same Git repository. Bounded read-only Git probes check the exact
unique registration, actual top-level/common-dir and per-worktree git-dir backlink;
redirected Git environments,
prunable/unregistered trees, symlinked directories or `.git` files do not establish
membership. The physical directory and forward/backlink identity are compared
again after source reads, and registration is checked independently
at Pre/Post; lost or unreadable membership cannot retire prior findings. No Git
probe is added for ordinary paths or generic prompts. The nearest readable project
marker within that tree owns the source; absent a marker, the registered worktree
itself is the boundary. Invalid nearer markers do not fall back. No other worktree
is activated through inventory or imports, and hidden/secret/build exclusions inside
each tree remain unchanged. These probes share the existing observation budget,
not a new timeout per worktree. Scope discovery does not switch session, contract,
cwd or permissions, and does not include external or arbitrary worktree directories.

JS module suffixes participate in prompt targets, default D02 inventory, reuse
families and the pinned JavaScript parser. Mixed JS-module fingerprints can be
compared; syntax capability markers still prevent claiming equivalent analysis
after a parser failure. This is source advice, not Node/browser module execution.
Targets and up to eight exact relative JS/TS import/export/require literals get
one-hop read priority before unrelated inventory. This uses parsed syntax, stays
inside the same observed project and shares the original budgets. It does not
resolve path aliases, infer extensions, traverse links or execute a module; a shadowed
`require` remains only a search hint. Missing parsers keep the existing explicit
lexical fallback, without claiming that this prioritization took place.

Delivery metadata is derived, not an audit/authority ledger:
`SULDE_HOME/cache/reuse-advice/delivery.json`. Identity binds canonical physical
workspace, host, session, explicit task/epoch when supplied; otherwise only the
observed prompt boundary. Pre/Post must match call ID and exact relative target
set. No global confirmation surface and no cross-session fallback. Cache updates
use a short nonblocking lock/CAS/atomic replace, outside source analysis. Maximum
64 rows/512 KiB; expired (seven days) and oldest derived rows may be discarded on
update. Losing a row means no matched post observation, not a successful check.
Prompt invalidation is host/session-wide (including a switch of worktree/task),
while source/call caches remain task/worktree-specific. It has independent atomic nonce slots (`epoch-*.json`, at most
4,096 slots, at most 256 bytes per current object), so a busy cache lock/CAS cannot
preserve an old prompt's matching eligibility. Slots include the full binding;
a collision or missing slot drops optional observations, never adopts another
session. Post rechecks the nonce around publication. Marker-write failure also
attempts to invalidate the matching cache row; both channels unavailable means an
unrecorded boundary, not a successfully observed epoch. No observer can establish
isolation across a lost upstream event or total metadata-storage failure; that
remains a coverage gap, not authority to continue or repeat a business operation.
An optional scope (up to eight relative targets and source hashes) is carried to
a bare continuation only with explicit, unchanged task_id **and** task_epoch,
in the same host/session/physical worktree and observed prompt epoch. Every target
is reread and must still match; changed/missing source or publication races drop
the optional advice. Other candidate sources are searched fresh, not inherited.
The new prompt still clears all pending calls. Cancellation, unrelated input,
task switches or absent task identity do not inherit the scope. Standard host
events without both task fields continue to get edit-boundary assistance, not
an inferred task binding. Scope metadata uses the existing disposable cache,
creates no authority, approval, graph or required project configuration.
Explicit cancel/pause text suppresses scanning and advice, while retiring existing
delivery metadata only; the Agent/host still owns execution and cancellation.
No original knowledge, effect, approval or engineering evidence is removed.
No prompt, code, command, output, credential or absolute project path is stored.
Errors/corruption/contention only produce diagnostics; native permissions survive.
Derived source references include a parser/fingerprint capability marker. Post
may retire an old pair only after both sources are reread at the same capability;
missing/degraded/changed capability or legacy markerless findings remain
unconfirmed. This marker is disposable evidence metadata, not authority.

The Hook reply is delivery-attempt evidence only, not Agent reading/adoption or
verified behavior. Agent checks consumers and affected behavior, records unresolved
or justified exceptions in its existing task report. This module cannot close a
task or claim an AI-quality/token benefit. Shell/MCP-generated writes without a
supported file event, nested execution whose host hides its child payload, dynamic
dispatch, external libraries and multi-language equivalence remain unobserved.
Hosts without live Hook context delivery can use the same `context(event,payload)`
contract at their supported input boundaries, but merely supporting CLI/MCP does
not imply automatic integration. No closed-stdin injection or provider restart.

Windows source-reader behavior, actual installed-host receipt and real Agent
adoption require their own validation; isolated Hook tests do not establish them.
