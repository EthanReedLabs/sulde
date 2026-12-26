"""Bounded interactive views; full audit/export stays in event_observer.

Reuse the status reader's source-prefix validation and torn-tail handling. Each
source/query checkpoint adds only selected counts and its latest bounded events.
"""
from collections import Counter
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import heapq
import json
from pathlib import Path

import event_observer as observer
import event_summary as summary


MAX_BYTES = 16 * 1024 * 1024
MAX_ROWS = 20_000
MAX_SOURCES = 512
KEEP = 200
SLOTS = 8
RESPONSE_BYTES = 30 * 1024  # Includes MCP content framing; leaves room for JSON-RPC.


def cache_directory(home, selection):
    return home / 'projections' / 'event-query-v1' / str(int(selection[:8], 16) % SLOTS)


class Selection:
    """A source/query's counts and latest events, not a copy of its history."""
    def __init__(self, value=None):
        self.counts = dict(value['counts']) if value else summary._counts([])
        self.counts.update({key: Counter(self.counts[key]) for key in summary.COUNTERS})
        self.latest = [(e['occurred_at'], e['event_id'], e) for e in value['events']] if value else []
        heapq.heapify(self.latest)

    def add(self, event):
        self.counts['events_total'] += 1
        self.counts['correlated_events'] += bool(event['correlation'])
        self.counts['latest_at'] = max(self.counts['latest_at'] or '', event['occurred_at'])
        for name, field in (('by_domain', 'domain'), ('by_type', 'type'),
                            ('by_outcome', 'outcome'), ('by_provider', 'provider')):
            self.counts[name][str(event[field])] += 1
        heapq.heappush(self.latest, (event['occurred_at'], event['event_id'], event))
        if len(self.latest) > KEEP:
            heapq.heappop(self.latest)

    def value(self):
        return {'counts': {**self.counts, **{key: dict(sorted(self.counts[key].items()))
                                           for key in summary.COUNTERS}},
                'events': [item[2] for item in sorted(self.latest)]}


def _matches(event, filters):
    return ((not filters['domains'] or event['domain'] in filters['domains'])
            and (not filters['providers'] or event['provider'] in filters['providers'])
            and all(event['correlation'].get(k) == v for k, v in filters['correlation'].items()))


def _valid(value, source, payload, generator, selection, filters):
    if not isinstance(value, dict) or set(value) != {'base', 'view', 'selection', 'checksum'}:
        return False
    try:
        if (value['selection'] != selection
                or value['checksum'] != observer.value_digest({k: v for k, v in value.items() if k != 'checksum'})
                or not summary._valid(value['base'], source, payload, generator)):
            return False
        view, base = value['view'], value['base']
        if not isinstance(view, dict) or set(view) != {'counts', 'events'}:
            return False
        counts, events = view['counts'], view['events']
        if not isinstance(counts, dict) or set(counts) != set(summary.TOTALS) or not isinstance(events, list):
            return False
        total = counts['events_total']
        if (not summary._integer(total) or total > base['counts']['events_total']
                or not summary._integer(counts['correlated_events'])
                or counts['correlated_events'] > total or len(events) != min(total, KEEP)):
            return False
        for key in summary.COUNTERS:
            values = counts[key]
            if (not isinstance(values, dict) or any(not isinstance(k, str) or not k
                    or not summary._integer(v) or v == 0 for k, v in values.items())
                    or sum(values.values()) != total):
                return False
        order = []
        for event in events:
            observer.validate_event(event)
            if (event['source']['name'] != source.logical_name or event['source']['kind'] != source.kind
                    or not 1 <= event['source']['line'] <= base['lines'] or not _matches(event, filters)):
                return False
            order.append((event['occurred_at'], event['event_id']))
        return (order == sorted(set(order))
                and counts['latest_at'] == (events[-1]['occurred_at'] if events else None))
    except (KeyError, TypeError, ValueError, RecursionError):
        return False


def _project(source, payload, previous, generator, selection, filters):
    base = previous['base'] if previous else None
    view = Selection(previous['view'] if previous else None)
    complete = Selection(previous['view'] if previous else None)
    offset = base['offset'] if base else 0
    line_limit = base['lines'] if base else 0
    if source.format == 'jsonl':
        tail = payload[offset:]
        try:
            line_limit += len(tail[:tail.rfind(b'\n') + 1].decode('utf-8').splitlines())
        except UnicodeError:
            pass  # The existing projector reports the entire source unreadable.

    def observe(row, original_source, line):
        event = source.adapter(row, original_source, line)
        if _matches(event, filters):
            view.add(event)
            if source.format == 'json' or line <= line_limit:
                complete.add(event)
        return event

    _, targets, report, entry, replayed = summary._project(
        replace(source, adapter=observe), payload, base, generator)
    if report['status'] == 'unreadable':
        return Selection().value(), targets, report, previous, replayed
    if entry is base and previous:
        current = previous
    else:
        current = {'base': entry, 'view': complete.value(), 'selection': selection}
        current['checksum'] = observer.value_digest(current)
    return view.value(), targets, report, current, replayed


def _new_rows(source, payload, previous):
    if previous and previous['base']['offset'] == len(payload):
        return 0
    if source.format == 'jsonl':
        offset = previous['base']['offset'] if previous else 0
        return len(payload[offset:].decode('utf-8', errors='replace').splitlines())
    try:
        value = json.loads(payload)
        if source.kind == 'self-repair-queue' and isinstance(value, list):
            return len(value)
        if source.kind == 'evolution-snapshot' and isinstance(value, dict) and isinstance(value.get('items'), list):
            return len(value['items'])
    except (ValueError, UnicodeError):
        pass
    return 1


def _finish(snapshot, *, include_events, include_sources, limit):
    """Bound the whole tool result, retaining totals and explicit truncation."""
    available = len(snapshot['sources'])
    if include_sources:
        snapshot['sources'] = [{k: v for k, v in r.items() if k != 'violation_fingerprints'}
                               for r in snapshot['sources'][:12]]
    else:
        snapshot.pop('sources')
    if include_events:
        snapshot['events'] = snapshot['events'][-limit:]
    else:
        snapshot.pop('events')

    def measure():
        snapshot['coverage']['source_details_returned'] = len(snapshot.get('sources', []))
        snapshot['coverage']['source_details_omitted'] = available - len(snapshot.get('sources', []))
        if include_events:
            snapshot['summary']['events_returned'] = len(snapshot['events'])
            snapshot['coverage']['events_truncated'] = snapshot['summary']['events_total'] > len(snapshot['events'])
        payload = json.dumps(snapshot, ensure_ascii=False)
        # The stdio MCP writer escapes non-ASCII characters in the outer frame.
        return len(json.dumps({'content': [{'type': 'text', 'text': payload}]}, ensure_ascii=True).encode('utf-8'))

    while measure() > RESPONSE_BYTES:
        if snapshot.get('sources'):
            snapshot['sources'].pop()
        elif snapshot.get('events'):
            snapshot['events'].pop(0)
        else:
            for name in ('summary', 'diagnostics'):
                for key in summary.COUNTERS:
                    snapshot[name].pop(key, None)
            snapshot['coverage']['breakdowns_omitted'] = True
            if measure() > RESPONSE_BYTES:
                raise observer.EventContractError('query metadata exceeds response budget')
    return snapshot


def collect_query(home: Path, *, workspaces=(), domains=(), providers=(), correlations=None,
                  limit=50, include_events=True, include_sources=False, source_offset=0,
                  persist_cache=True):
    if type(limit) is not int or not 1 <= limit <= KEEP:
        raise observer.EventContractError('query limit must be between 1 and 200')
    if type(source_offset) is not int or source_offset < 0:
        raise observer.EventContractError('source_offset must be nonnegative')
    policy = observer._privacy.load_policy(home)
    privacy = observer._privacy.privacy_envelope(policy)
    if privacy['observationEnabled'] is not True:
        return observer._disabled_snapshot(policy, include_events=include_events)
    filters = {'domains': sorted(set(domains)), 'providers': sorted(set(providers)),
               'correlation': observer.safe_correlation(correlations or {})}
    selection = observer.value_digest(filters)
    generator = hashlib.sha256((summary._generator() + selection).encode()
                               + Path(__file__).read_bytes()).hexdigest()
    discovery = {'remaining': MAX_BYTES, 'read': 0, 'deferred': set()}
    sources = observer.discover_sources(home, workspaces, discovery_budget=discovery)
    counts, reports, targets, cuts, events = summary._counts([]), [], set(), [], []
    reads, writes, deferred = Counter(), Counter(), Counter()
    reused = tailed = rebuilt = discarded = replayed = bytes_read = cache_bytes = 0
    bytes_read = min(discovery['read'], MAX_BYTES)
    unreadable_identities = discovery.get('unreadable', set())
    if unreadable_identities:
        deferred['source_identity_unreadable'] = len(unreadable_identities)
    if discovery['deferred'] - unreadable_identities:
        deferred['source_identity_budget'] = len(discovery['deferred'] - unreadable_identities)
    next_offset = min(len(sources), source_offset + MAX_SOURCES)
    for index in range(source_offset, next_offset):
        source = sources[index]
        remaining = MAX_BYTES - bytes_read
        if remaining <= 0:
            deferred['read_budget'] += 1
            next_offset = index
            break
        key = observer._projection_cache.source_key(source.kind, source.logical_name)
        target = cache_directory(home, selection) / f'{key}.json'
        safe = summary._safe(target, home)
        value, read_status = {}, 'unsafe_path'
        if safe:
            try:
                size = target.stat().st_size if target.is_file() else 0
                if size + 1 > MAX_BYTES - cache_bytes:
                    read_status = 'cache_read_budget'
                else:
                    cache_bytes += size + 1
                    value, read_status = observer._projection_cache.load_cache(target, max_bytes=size)
            except (OSError, ValueError, RecursionError):
                read_status = 'invalid'
        payload, unreadable = observer._read_source_payload(source, max_bytes=remaining)
        # An I/O error can follow a partial read of unknown length. Reserve its
        # full allowance instead of pretending it consumed zero bytes.
        pre_read_rejection = any(i['category'] == 'unsafe_source' for i in unreadable['issues'])
        bytes_read += len(payload) if payload is not None else (0 if pre_read_rejection else remaining)
        if unreadable['status'] == 'deferred':
            deferred['read_budget'] += 1
            next_offset = index
            break
        candidate = value.get('sources', {}).get(key)
        previous = candidate if payload is not None and _valid(
            candidate, source, payload, generator, selection, filters) else None
        if candidate is not None and previous is None:
            discarded += 1
            read_status = 'source_mismatch_or_invalid'
        reads[read_status] += 1
        if payload is None:
            current, settled, report, entry, parsed = Selection().value(), [], unreadable, None, 0
            rebuilt += 1
        else:
            if _new_rows(source, payload, previous) > MAX_ROWS - replayed:
                deferred['row_budget'] += 1
                next_offset = index
                break
            current, settled, report, entry, parsed = _project(
                source, payload, previous, generator, selection, filters)
            if previous is None:
                rebuilt += 1
            elif previous['base']['offset'] == len(payload):
                reused += 1
            else:
                tailed += 1
        counts = summary._merge(counts, current['counts'])
        events = heapq.nlargest(KEEP, events + current['events'], key=lambda e: (e['occurred_at'], e['event_id']))
        reports.append(report)
        targets.update(settled)
        replayed += parsed
        cuts.append({'key': key, 'kind': source.kind, 'logicalName': source.logical_name,
                     'bytes': len(payload) if payload is not None else None,
                     'sha256': hashlib.sha256(payload).hexdigest() if payload is not None else None,
                     'status': report['status']})
        if not safe:
            write_status = 'unsafe_path'
        elif not persist_cache:
            write_status = 'read_only'
        elif entry is None or entry is previous:
            write_status = 'unchanged' if previous else 'not_cacheable'
        elif not summary._safe(target, home):
            write_status = 'unsafe_path'
        else:
            write_status = observer._projection_cache.write_cache(
                target, sources={key: entry}, as_of_seq=entry['base']['report']['rows'] - 1,
                source_revision=entry['base']['prefix'])
        writes[write_status] += 1

    complete = (source_offset == 0 and next_offset == len(sources) and not deferred
                and all(r['status'] != 'unreadable' for r in reports))
    diagnostics = observer._summary([], reports)
    settled = sum(fp in targets for r in reports for fp in r['violation_fingerprints'])
    diagnostics.update(scope='all_processed_sources', complete=complete,
                       settled_contract_violations=settled,
                       contract_violations=max(0, diagnostics['historical_contract_violations'] - settled))
    diagnostics['contract_healthy'] = diagnostics['contract_violations'] == 0 if complete else None
    filtered = any(filters.values())
    selected = {**counts, 'scope': 'query' if filtered else 'all_processed_sources',
                'count_status': 'complete_for_declared_sources' if complete else 'partial',
                'contract_healthy': None if filtered else diagnostics['contract_healthy']}
    if not filtered:
        selected = {**diagnostics, **selected}
    snapshot = {
        'schema': observer.SNAPSHOT_SCHEMA, 'stateVersion': observer.PROJECTION_STATE_VERSION, 'queryVersion': 1,
        'asOfSeq': sum(r['rows'] for r in reports) - 1, 'sourceRevision': observer.value_digest(cuts),
        'generated_at': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
        'read_only': True, 'authoritative_sources_unchanged': True, 'privacy': privacy,
        'summary': selected, 'diagnostics': diagnostics, 'sources': reports,
        'events': sorted(events, key=lambda e: (e['occurred_at'], e['event_id'])),
        'coverage': {'query_id': selection, 'declared_sources_complete': complete, 'sources_discovered': len(sources),
                     'sources_processed': len(reports), 'source_offset': source_offset,
                     'next_source_offset': next_offset if next_offset < len(sources) else None,
                     'inventory_revision': observer.value_digest([(s.kind, s.logical_name) for s in sources]),
                     'deferred': dict(deferred), 'pagination': 'independent snapshots; not an atomic global view',
                     'not_collected': ['hook-observer/observations.sqlite3', 'life/problems/ledger.sqlite3'],
                     'hook_evidence': 'Use the existing read-only Hook queue/archive reader with a project/time window; no events here is not evidence of no Hook.',
                     'full_audit': 'event-observer.py verify (explicit full declared-source audit)',
                     'budget': {'source_bytes': MAX_BYTES, 'cache_bytes': MAX_BYTES,
                                'new_rows': MAX_ROWS, 'sources': MAX_SOURCES},
                     'source_bytes_read_or_reserved': bytes_read, 'cache_bytes_reserved': cache_bytes},
        'projectionCache': {
            'status': ('empty' if not reports else 'full_rebuild' if rebuilt == len(reports)
                       else 'mixed' if rebuilt else 'tail_replay' if tailed else 'hit'),
            'readStatus': next(iter(reads)) if len(reads) == 1 else 'mixed',
            'writeStatus': next(iter(writes)) if len(writes) == 1 else 'mixed',
            'readStatuses': dict(reads), 'writeStatuses': dict(writes),
            'sourcesReused': reused, 'sourcesTailReplayed': tailed, 'sourcesRebuilt': rebuilt,
            'entriesDiscarded': discarded, 'rowsReplayed': replayed}}
    return _finish(snapshot, include_events=include_events, include_sources=include_sources, limit=limit)
