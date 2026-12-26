# Evidence package synchronization

`scripts/release/sync_evidence.py` adopts the existing task-level v1 plan and
receipt format. It copies explicit local evidence packages; it is not a service,
authority provider, installer or automatic deletion policy.

The queue package contains SHA256.json and PENDING.json, with optional
SOURCE-COMMIT.json. Both list manifests and older path-keyed manifests are read.
The source files, metadata, count and total size must match the immutable plan.
The receipt filename is reserved. Absolute paths, parent traversal and symlinked
inputs are rejected for that transfer; unrelated work is unaffected.
Package names are literal single components, not normalized path aliases. The
same physical source directory cannot be counted twice under another spelling.

The default queue is the caller's `.ai-workspace/pending-archives`; the default
destination root is `/Volumes/Optimus/Sulde/tasks`. Callers may explicitly select
source, mounted volume and existing destination root. No missing volume or
destination-root ancestors are created. The plan output parent must already exist.

```sh
python3 -B scripts/release/sync_evidence.py --source-root /absolute/queue plan /absolute/plan.json package
python3 -B scripts/release/sync_evidence.py --source-root /absolute/queue apply /absolute/plan.json
```

Plan generation validates inputs but performs no destination writes. It never
executes an apply operation. Apply revalidates the exact plan/source, pins the
existing mounted volume and task-root directory descriptors, and uses relative
no-follow operations for child paths. Root identity and mount checks surround
operations; replacement cannot redirect creation to a same-named internal tree.
Each source package is also pinned until its local receipt is published. Local
plan output uses the same anchored-directory operations. Replacing a source or
output parent cannot redirect creation into a foreign directory; the operation
reports incomplete and keeps any already-created owned data for inspection.
Anchored-copy guarantees currently require POSIX dir_fd/O_NOFOLLOW support.
Unsupported platforms return an explicit incomplete result; native Windows is
unverified, not covered by constructed mount facts in local tests.

Files use exclusive creation, owner-only modes, fsync and content readback. An
identical existing file is reused after reading it; different or partial content
is preserved as a conflict. There is no truncate, unlink or overwrite path.
All files must be re-read before a successful receipt is published. An existing
receipt must match source/target/plan/manifest/counts and result semantics. Paired
receipts must be byte-identical. A remote-only receipt can be completed locally
after full verification; an inconsistent receipt remains a visible conflict.

Exit 0 reports planned/synced_verified, not business completion or permission.
Exit 2 reports incomplete, the actual known stage, errno/path and the need to
inspect files/receipts before retry. Partial data and original source remain.
Repeated invocation is an explicit caller decision; the tool does not retry,
repair mounts, change ACLs, settle unrelated history or authorize other tools.

Tests inject faults at filesystem boundaries around the real copier. A simulated
mount fact proves only the protocol/anchoring behavior, not a real mounted volume.
Production recovery needs actual target readback. Successful copying cannot
retroactively prove the cause of an earlier EINVAL.
