"""工作台只读投影：任务定义、运行记录与成果分开读取，不推测业务阶段。"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta
import hashlib
from statistics import median
import time

from .. import config
from . import agents, artifact_retention, library, session_store


def metrics(rows: list[dict]) -> dict:
    durations = [r['duration'] for r in rows if r['duration'] > 0]
    token_rows = [r for r in rows if r['tokens'] > 0]
    return {'runs': len(rows), 'ok': sum(r['status'].startswith('success') for r in rows),
            'tokens': sum(r['tokens'] for r in token_rows), 'token_samples': len(token_rows),
            'duration_samples': len(durations),
            'median_duration': median(durations) if durations else None}


def _failed(row: dict) -> bool:
    return row['status'].startswith('error') or row['status'] == 'failed'


def _run_days(rows: list[dict], now: float) -> list[dict]:
    # 按服务器本地日历日分桶；空记录不代表已确认「触发条件未满足」。
    today = datetime.fromtimestamp(now).date()
    dates = [(today - timedelta(days=offset)).isoformat() for offset in range(29, -1, -1)]
    buckets = {day: [] for day in dates}
    for row in rows:
        day = datetime.fromtimestamp(row['ts']).date().isoformat()
        if row['ts'] <= now and day in buckets:
            buckets[day].append(row)
    days = []
    for day, items in buckets.items():
        stats = metrics(items)
        failed = sum(map(_failed, items))
        unknown = len(items) - stats['ok'] - failed
        days.append({'date': day, **stats, 'failed': failed, 'unknown': unknown,
                     'status': 'error' if failed else 'ok' if stats['ok'] else 'unknown',
                     'last_ts': max((r['ts'] for r in items), default=None)})
    return days


def _artifact_groups() -> dict:
    rows = session_store._conn().execute(
        'SELECT a.session_key,COUNT(*) FROM artifacts a JOIN turns t '
        'ON t.id=a.turn_id AND t.session_key=a.session_key GROUP BY a.session_key'
    ).fetchall()
    counts = Counter()
    for key, count in rows:
        owner = session_store._ownership_fields(key).get('agent_id') or ''
        counts[owner] += count
    return dict(counts)


def overview(jobs: list[dict], now: float | None = None) -> dict:
    now = time.time() if now is None else now
    c = agents._conn()
    rows = [dict(zip(('id', 'agent_id', 'job_id', 'ts', 'status', 'tokens', 'duration'), row))
            for row in c.execute('SELECT id,agent_id,job_id,ts,status,tokens,duration FROM agent_runs '
                                 'ORDER BY ts DESC,id DESC')]
    recent_runs, job_runs = defaultdict(list), defaultdict(list)
    calendar_agents, calendar_jobs = defaultdict(list), defaultdict(list)
    for row in rows:
        if now - 31 * 86400 <= row['ts'] <= now:
            calendar_agents[row['agent_id']].append(row)
            calendar_jobs[row['job_id']].append(row)
        mark = {k: row[k] for k in ('id', 'ts', 'status')}
        if len(recent_runs[row['agent_id']]) < 24:
            recent_runs[row['agent_id']].append(mark)
        if len(job_runs[row['job_id']]) < 24:
            job_runs[row['job_id']].append(mark)
    recent = [row for row in rows if now - 7 * 86400 <= row['ts'] <= now]
    by_agent, by_job = defaultdict(list), defaultdict(list)
    for row in recent:
        by_agent[row['agent_id']].append(row)
        by_job[row['job_id']].append(row)
    counts = Counter(row['agent_id'] for row in rows)
    job_counts = Counter(row['job_id'] for row in rows)
    artifacts, works = _artifact_groups(), library.visible_counts()
    owners = [{**{k: a[k] for k in ('id', 'name', 'avatar', 'main_conv')},
               'stats': metrics(by_agent[a['id']]), 'runs': counts[a['id']],
               'recent_runs': list(reversed(recent_runs[a['id']])),
               'run_days': _run_days(calendar_agents[a['id']], now),
               'artifacts': artifacts.get(a['id'], 0), 'works': works.get(a['id'], 0)}
              for a in agents.list_agents()]
    return {'agents': owners, 'jobs': [_public_job(j, metrics(by_job[j['id']]), job_counts[j['id']],
                                                  list(reversed(job_runs[j['id']])),
                                                  _run_days(calendar_jobs[j['id']], now)) for j in jobs],
            'stats': metrics(recent), 'runs': len(rows), 'artifacts': sum(artifacts.values()),
            'works': sum(works.values()), 'generated_at': now}


def compact_overview(jobs: list[dict], now: float | None = None) -> dict:
    """工作台首屏：日期轴共享，空日省略，不读正文、附件、作品或窗口外的运行明细。"""
    now = time.time() if now is None else now
    start = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=29)
    dates = [(start.date() + timedelta(days=i)).isoformat() for i in range(30)]
    c = agents._conn()
    owner_counts, job_counts, latest = Counter(), Counter(), {}
    for aid, jid, count, ts in c.execute('SELECT agent_id,job_id,COUNT(*),MAX(ts) FROM agent_runs GROUP BY agent_id,job_id'):
        owner_counts[aid] += count
        job_counts[jid] += count
        latest[aid] = max(ts, latest.get(aid, ts))

    owner_days, job_days = defaultdict(lambda: defaultdict(list)), defaultdict(lambda: defaultdict(list))
    recent, owner_recent = [], defaultdict(list)
    for aid, jid, ts, status, tokens, duration in c.execute(
        'SELECT agent_id,job_id,ts,status,tokens,duration FROM agent_runs WHERE ts BETWEEN ? AND ?',
        (start.timestamp(), now),
    ):
        row = {'ts': ts, 'status': status, 'tokens': tokens, 'duration': duration}
        i = (datetime.fromtimestamp(ts).date() - start.date()).days
        owner_days[aid][i].append(row)
        job_days[jid][i].append(row)
        if ts >= now - 7 * 86400:
            recent.append(row)
            owner_recent[aid].append(row)

    def calendar(buckets):
        # 每个非空日：[日期序号，总数，成功数，失败数，Token，中位耗时，最近时间]。
        cells = []
        for i, rows in sorted(buckets.items()):
            stats = metrics(rows)
            cells.append([i, stats['runs'], stats['ok'], sum(map(_failed, rows)), stats['tokens'],
                          stats['median_duration'], max(r['ts'] for r in rows)])
        return cells

    owners = []
    for a in agents.list_agents():
        aid = a['id']
        stats = metrics(owner_recent[aid])
        owners.append({'id': aid, 'name': a['name'], 'avatar': a['avatar'], 'runs': owner_counts[aid],
                       'stats': {'tokens': stats['tokens'], 'median_duration': stats['median_duration']},
                       'latest_ts': latest.get(aid), 'calendar': calendar(owner_days[aid])})
    items = []
    for j in jobs:
        jid, status = j['id'], j.get('last_status') or ''
        items.append({'id': jid, 'name': j.get('name') or '定时任务', 'agent_id': j.get('agent_id') or '',
                      'enabled': bool(j.get('enabled')), 'runs': job_counts[jid], 'calendar': calendar(job_days[jid]),
                      'last_status': ('success' if status.startswith('success') else 'error') if status else ''})
    return {'dates': dates, 'agents': owners, 'jobs': items, 'stats': metrics(recent), 'runs': sum(owner_counts.values())}


def _public_job(job: dict, stats: dict, count: int, recent_runs: list[dict], run_days: list[dict]) -> dict:
    # 概览不回传 prompt、命令、目录或 webhook 密钥；编辑仍走原接口。
    sch = job.get('schedule') or {}
    safe_schedule = {k: sch[k] for k in ('kind', 'expr', 'at', 'seconds', 'minutes') if k in sch}
    return {'id': job['id'], 'name': job.get('name') or '定时任务',
            'agent_id': job.get('agent_id') or '', 'enabled': bool(job.get('enabled')),
            'mode': job.get('mode') or 'agent', 'schedule': safe_schedule,
            'conv': config.conversation_id_for_key(job.get('conv') or 'task:' + job['id']),
            'last_status': job.get('last_status') or '', 'stats': stats, 'runs': count,
            'recent_runs': recent_runs, 'run_days': run_days}


def runs(agent_id: str, job_id: str = '', before: int = 0, limit: int = 30, *, compact: bool = False) -> dict:
    c = agents._conn()
    # 任务移动后 ID 不变，任务历史应包含转移前的运行；Agent 总历史仍按原归属读取。
    clauses, args = (['job_id=?'], [job_id]) if job_id else (['agent_id=?'], [agent_id])
    if before:
        clauses.append('id<?')
        args.append(before)
    limit = max(1, min(limit, 100))
    fields = ('id', 'job_id', 'job_name', 'ts', 'status', 'text', 'tokens', 'duration', 'tool_calls',
              'agent_id', 'turn_id', 'source_turn_id', 'source_text_hash')
    rows = c.execute('SELECT ' + ','.join(fields) + ' FROM agent_runs WHERE ' +
                     ' AND '.join(clauses) + ' ORDER BY id DESC LIMIT ?', (*args, limit + 1)).fetchall()
    items = [_run_summary(dict(zip(fields, row))) for row in rows[:limit]]
    if compact:
        items = [{'id': r['id'], 'ts': r['ts'], 'tokens': r['tokens'], 'duration': r['duration'],
                  'status': 'success' if r['status'].startswith('success') else 'error' if _failed(r) else 'unknown',
                  'linked': bool(r['target'])} for r in items]
    return {'items': items, 'next': items[-1]['id'] if len(rows) > limit else None}


def _verified_turn(run: dict, turn_id: int | None, *, copied: bool = False):
    if turn_id is None:
        return None
    row = agents._conn().execute(
        'SELECT id,session_key,ts,assistant_text FROM turns WHERE id=? AND ts<=?', (turn_id, run['ts'])
    ).fetchone()
    if not row:
        return None
    digest = hashlib.sha256((row[1] + '\0' + row[3]).encode()).hexdigest()
    if not copied and run.get('source_text_hash'):
        if digest != run['source_text_hash']:
            return None
    elif row[3][:4000] != run['text']:
        return None
    if copied:
        owner = agents.get(run['agent_id'])
        if not owner or row[1] != agents.main_session_key(owner) or abs(row[2] - run['ts']) > .001:
            return None
    return {'id': row[0], 'key': row[1], 'ts': row[2], 'text': row[3]}


def conv_for_key(key: str) -> str:
    conv = 'main' if key == config.SESSION_KEY else config.conversation_id_for_key(key)
    if not (key == config.SESSION_KEY or key.startswith(('session:', 'web:', 'task:', 'voice-chat:'))):
        return ''
    return conv if conv and config.resolve_session_key('web', conv) == key else ''


def _turn_target(turn: dict | None) -> dict | None:
    if not turn or not (conv := conv_for_key(turn['key'])):
        return None
    return {'conv': conv, 'turn_id': turn['id'], 'ts': turn['ts']}


def _run_summary(run: dict) -> dict:
    source = _verified_turn(run, run['source_turn_id'])
    run['target'] = _turn_target(source or _verified_turn(run, run['turn_id'], copied=True))
    for field in ('source_turn_id', 'turn_id', 'source_text_hash'):
        run.pop(field)
    return run


def run_detail(run_id: int, *, target_only: bool = False) -> dict:
    c = agents._conn()
    fields = ('id', 'agent_id', 'job_id', 'job_name', 'ts', 'status', 'text',
              'turn_id', 'source_turn_id', 'tokens', 'duration', 'tool_calls', 'source_text_hash')
    row = c.execute('SELECT ' + ','.join(fields) + ' FROM agent_runs WHERE id=?', (run_id,)).fetchone()
    if not row:
        raise KeyError('运行记录不存在')
    run = dict(zip(fields, row))
    source = _verified_turn(run, run['source_turn_id'])
    result = source or _verified_turn(run, run['turn_id'], copied=True)
    if target_only:
        return {'target': _turn_target(result)}
    run['text'] = result['text'] if result else run['text']
    run.pop('source_text_hash', None)
    run['source_linked'] = bool(source)
    run['target'] = _turn_target(result)
    run['tools'] = _tools(source)
    run['artifacts'] = session_store.turn_artifacts(source['key'], source['id']) if source else []
    run['artifact_conv'] = conv_for_key(source['key']) if source else ''
    return run


def _tools(source: dict | None) -> list[dict]:
    if not source:
        return []
    events = session_store.load_turn_events(source['key'], source['id']) or []
    # 只展示工具名称和明确记录的状态，不扩散工具参数、输出或凭据。
    return [{'name': str(e.get('name') or '工具'),
             'status': ('ok' if e.get('ok') else 'error') if 'preview' in e else 'unknown',
             'children': len(e.get('subs') or [])}
            for e in events if isinstance(e, dict) and e.get('type') == 'tool']


def artifacts(agent_id: str, before: int = 0, limit: int = 30) -> dict:
    limit = max(1, min(limit, 100))
    c = session_store._conn()
    rows = c.execute(f'SELECT a.rowid,a.session_key,a.turn_id,t.ts,{artifact_retention.FIELDS} '
                     f'FROM artifacts a {artifact_retention.JOIN} '
                     'JOIN turns t ON t.id=a.turn_id AND t.session_key=a.session_key '
                     'WHERE (?=0 OR a.rowid<?) ORDER BY a.rowid DESC', (before, before))
    items = []
    for cursor, key, turn_id, ts, *metadata in rows:
        owner = session_store._ownership_fields(key).get('agent_id') or ''
        if owner != agent_id:
            continue
        item = dict(cursor=cursor, turn_id=turn_id, ts=ts, conv=conv_for_key(key),
                    **artifact_retention.card(metadata))
        items.append(item)
        if len(items) > limit:
            break
    return {'items': items[:limit], 'next': items[limit - 1]['cursor'] if len(items) > limit else None}
