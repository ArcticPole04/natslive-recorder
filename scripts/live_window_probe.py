"""NATSLIVE 开播窗口监测 v2（只读）。

用法：
  python live_window_probe.py             # 巡检：在播则记录窗口；无在播则看是否有"即将/刚刚"开播
  python live_window_probe.py --coverage  # 收尾对账：今日已开播场次 vs 已测窗口，报漏测

输出约定（供定时任务判断）：
  NO_LIVE                    无在播，且无临近开播
  STARTING_SOON ...          无在播，但有节目在 ±15 分钟内开播（需要加密巡检）
  LIVE_ALREADY_TESTED        在播但本窗口已测过
  NEW_WINDOW ...             在播且新窗口，已记录
  COVERAGE_OK                今日无漏测且全部 VERIFIED（退出码 0）
  COVERAGE_ZERO_EPISODES     今日无已结束节目（退出码 0）
  COVERAGE_GAP ...           今日存在未测场次（退出码 2）
  COVERAGE_WITH_FAILURES ... 今日无未测但存在未通过场次（退出码 2）
  COVERAGE_INCOMPLETE ...    节目清单分页截断，无法证明当日覆盖完整（退出码 2）
  PROBE_ERROR ...            网络、接口或账本查询失败（退出码 1）
"""
import json
import os
import sqlite3
import sys
import urllib.request
import urllib.error
import ssl
import time
import datetime

from pathlib import Path
ROOT = str(Path(__file__).resolve().parents[1])
sys.path.insert(0, ROOT)
try:
    from recorder.naming import _FileLock
    from recorder.util import redact_error, write_json_atomic
except Exception:  # 兜底：p1 不可用时退化为普通写
    _FileLock = None
    write_json_atomic = None
    def redact_error(text, limit=300):
        return "[REDACTED]"
from pathlib import Path as _Path
LOCK = _Path(ROOT) / 'logs' / '.live_windows.lock'
STATE = os.path.join(ROOT, 'logs', 'live_windows.json')
EVID = os.path.join(ROOT, 'logs', 'live_probe.jsonl')
DB = os.path.join(ROOT, 'media', '.natslive', 'recorder.sqlite')
UA = 'com.cookpad.android.cookpad_tv/1001006; Android/34; Pixel 7; --;'
JST = datetime.timezone(datetime.timedelta(hours=9))
PROBE_RETRY_ATTEMPTS = 6
PROBE_RETRY_BASE_S = 2.0
PROBE_RETRY_CAP_S = 16.0
PROBE_RETRY_BUDGET_S = 90.0
PROBE_LONG_TERM_FAILURES = 3
PROBE_LONG_TERM_SECONDS = 45 * 60


class ProbeNetworkFailure(RuntimeError):
    def __init__(self, stage, attempts, cause):
        self.stage = stage
        self.attempts = attempts
        self.cause = cause
        super().__init__(f'{stage} failed after {attempts} attempt(s): {type(cause).__name__}: {cause}')


def _is_transient_network_error(exc):
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in (408, 429) or 500 <= exc.code < 600
    if isinstance(exc, (urllib.error.URLError, ssl.SSLError, ConnectionError, TimeoutError)):
        return True
    kind = getattr(exc, 'kind', None)
    if kind is not None and str(getattr(kind, 'value', kind)) == 'TRANSIENT':
        return True
    return False


def retry_network(stage, fn, *, attempts=None, base_s=None, cap_s=None, budget_s=None,
                  sleep=time.sleep, now=time.monotonic):
    attempts = PROBE_RETRY_ATTEMPTS if attempts is None else max(1, int(attempts))
    base_s = PROBE_RETRY_BASE_S if base_s is None else float(base_s)
    cap_s = PROBE_RETRY_CAP_S if cap_s is None else float(cap_s)
    budget_s = PROBE_RETRY_BUDGET_S if budget_s is None else float(budget_s)
    started = now()
    last = None
    for i in range(1, attempts + 1):
        try:
            out = fn()
        except Exception as e:
            last = e
            if not _is_transient_network_error(e) or i >= attempts:
                raise ProbeNetworkFailure(stage, i, e) from e
            delay = min(base_s * (2 ** (i - 1)), cap_s)
            if now() - started + delay > budget_s:
                raise ProbeNetworkFailure(stage, i, e) from e
            sleep(delay)
            continue
        if i > 1:
            print(f'probe retry recovered stage={stage} attempts={i} elapsed_s={now() - started:.2f}', file=sys.stderr)
        return out, i
    raise ProbeNetworkFailure(stage, attempts, last)


def _gql_once(op, idt, query):
    h = {'Content-Type': 'application/json', 'X-Authorization': 'Bearer ' + idt,
         'X-COOKPAD-TV-APP-VERSION': '261104', 'X-COOKPAD-TV-OS-VERSION': '34',
         'X-COOKPAD-TV-CDID': 'android:monitor-0002', 'User-Agent': UA}
    r = op.open(urllib.request.Request('https://api.natslive.jp/api/graphql',
                                       data=json.dumps({'query': query}).encode(), headers=h, method='POST'), timeout=30)
    return json.loads(_read_response(r))


def gql(op, idt, query):
    result, _ = retry_network('graphql', lambda: _gql_once(op, idt, query))
    return result


def parse_ts(s):
    if not s:
        return None
    return datetime.datetime.fromisoformat(s.replace('Z', '+00:00'))


def _numeric_id(key):
    """兼容三种 key：纯数字、GraphQL 全局 id（base64 Episode-18280）、旧格式 gid|startedAt。"""
    import base64
    s = str(key).split('|')[0]
    if s.isdigit():
        return int(s)
    try:
        raw = base64.b64decode(s + '=' * (-len(s) % 4)).decode('utf-8', 'ignore')
        return int(raw.rsplit('-', 1)[-1])
    except Exception:
        return None


def load_state(path=None):
    """返回 {'tested': [{'id':int,'result':str,'at':str,'history':[...]}]}，自动兼容旧字符串条目。"""
    path = path or STATE
    if not os.path.exists(path):
        return {'tested': []}
    with open(path, encoding='utf-8') as handle:
        raw = json.load(handle)
    out = []
    for item in raw.get('tested', []):
        if isinstance(item, str):
            nid = _numeric_id(item)
            out.append({'id': nid, 'result': 'SEEN', 'at': '', 'history': [],
                        'legacy_key': item})
        elif isinstance(item, dict):
            nid = item.get('id', _numeric_id(item.get('key', '')))
            entry = {'id': nid, 'result': item.get('result', 'SEEN'),
                     'at': item.get('at', ''), 'history': item.get('history', [])}
            if item.get('note'):
                entry['note'] = item['note']
            out.append(entry)
    return {'tested': out}


def _write_state_fallback(st: dict) -> None:
    with open(STATE, 'w', encoding='utf-8') as handle:
        json.dump(st, handle, ensure_ascii=False)


def save_state(st):
    if _FileLock and write_json_atomic:
        with _FileLock(LOCK):
            write_json_atomic(STATE, st)
    else:
        _write_state_fallback(st)


def mark_tested(episode_id, result, note=''):
    """把某期节目的测试结果写回状态（锁内读改写，冲突时更新并记 history）。"""
    import datetime as _dt
    nid = _numeric_id(episode_id)
    now = _dt.datetime.now(_dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    if _FileLock:
        with _FileLock(LOCK):
            st = load_state()
            found = False
            for e in st['tested']:
                if e.get('id') == nid:
                    if result == 'SEEN' and e.get('result') != 'SEEN':
                        return  # stale passive poll must not erase a recording result
                    if e.get('result') != result:
                        e.setdefault('history', []).append({'result': e.get('result'), 'at': e.get('at')})
                    e['result'] = result
                    e['at'] = now
                    if note:
                        e['note'] = note
                    found = True
                    break
            if not found:
                st['tested'].append({'id': nid, 'result': result, 'at': now, 'note': note, 'history': []})
            if write_json_atomic:
                write_json_atomic(STATE, st)
            else:
                _write_state_fallback(st)
    else:
        st = load_state()
        st['tested'].append({'id': nid, 'result': result, 'at': now, 'note': note, 'history': []})
        _write_state_fallback(st)


_LEDGER_RESULTS = {'VERIFIED': 'VERIFIED', 'PARTIAL': 'PARTIAL', 'FATAL': 'FAILED',
                   'UNKNOWN': 'UNKNOWN', 'ALREADY_COMPLETE': 'VERIFIED',
                   'LOST': 'FAILED', 'INTERRUPTED': 'FAILED'}
_ACTIVE_STATES = {'RUNNING', 'PUBLISHING'}


def _read_ledger_rows(path):
    conn = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=2.0)
    try:
        rows = conn.execute("SELECT run_id, state, request, changed FROM runs "
                            "WHERE mode='live' ORDER BY rowid").fetchall()
    finally:
        conn.close()
    out = {}
    for run_id, state, request, changed in rows:
        try:
            req = json.loads(request or '{}')
            nid = int(str(req.get('episode')))
        except (TypeError, ValueError, json.JSONDecodeError, AttributeError):
            continue
        rec = out.setdefault(nid, {'result': None, 'active': False, 'state': None,
                                   'run_id': None, 'changed': None})
        if state in _ACTIVE_STATES:
            rec['active'] = True
            rec['state'] = state
            rec['run_id'] = run_id
            rec['changed'] = changed
            continue
        mapped = _LEDGER_RESULTS.get(state)
        if mapped is not None:
            rec['result'] = mapped
            rec['state'] = state
            rec['run_id'] = run_id
            rec['changed'] = changed
    return out


def ledger_status(path=None):
    """Read-only episode view from recorder.sqlite (single source of truth, D3A).
    Missing/locked/corrupt DB or missing table degrades to {} without raising.
    """
    p = path or DB
    if not p or not os.path.isfile(p):
        return {}
    try:
        return _read_ledger_rows(p)
    except (sqlite3.Error, OSError, ValueError):
        return {}


def ledger_status_detail(path=None):
    """Return ('empty'|'ok'|'unreadable', mapping, error_type) while preserving module-level ledger_status mock seam."""
    out = ledger_status(path)
    if out:
        return 'ok', out, ''
    p = path or DB
    if not p:
        return 'empty', {}, ''
    try:
        os.stat(p)
    except FileNotFoundError:
        return 'empty', {}, ''
    except OSError as exc:
        return 'unreadable', {}, type(exc).__name__
    try:
        rows = _read_ledger_rows(p)
        return 'ok', rows, ''
    except (sqlite3.Error, OSError, ValueError) as exc:
        return 'unreadable', {}, type(exc).__name__


def _probe_state_path():
    return os.path.join(os.path.dirname(EVID), 'live_probe_state.json')


def load_probe_state(path=None):
    try:
        with open(path or _probe_state_path(), encoding='utf-8') as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError('INVALID_PROBE_STATE')
    return data


def save_probe_state(st):
    p = _probe_state_path()
    if not _FileLock or not write_json_atomic:
        raise RuntimeError('PROBE_STORAGE_UNAVAILABLE')
    with _FileLock(_Path(p + '.lock'), timeout=10):
        write_json_atomic(p, st)


def note_probe_success():
    prev = load_probe_state()
    now = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    save_probe_state({'consecutive_failures': 0, 'first_failure_ts': None,
                      'last_failure_ts': prev.get('last_failure_ts'), 'last_success_ts': now,
                      'last_stage': None, 'last_error_type': None, 'last_error_message': None,
                      'long_term_unreachable': False})


def record_probe_error(stage, exc, attempts=None, error_type=None, error_message=None):
    """Persist a query/token-free probe failure (with attempts and consecutive/long-term state)."""
    now = datetime.datetime.now(datetime.timezone.utc)
    ts = now.strftime('%Y-%m-%dT%H:%M:%SZ')
    etype = error_type or type(exc).__name__
    emsg = error_message if error_message is not None else redact_error(exc, 300)
    n_attempts = int(attempts if attempts is not None else (getattr(exc, 'attempts', 1) or 1))
    prev = load_probe_state()
    prev_c = int(prev.get('consecutive_failures') or 0)
    first = prev.get('first_failure_ts') if prev_c > 0 else None
    if prev_c > 0 and first:
        consecutive = prev_c + 1
    else:
        consecutive = 1
        first = ts
    try:
        age_s = max(0.0, (now - parse_ts(first)).total_seconds())
    except Exception:
        age_s = 0.0
    long_term = consecutive >= PROBE_LONG_TERM_FAILURES or age_s >= PROBE_LONG_TERM_SECONDS
    save_probe_state({'consecutive_failures': consecutive, 'first_failure_ts': first,
                      'last_failure_ts': ts, 'last_success_ts': prev.get('last_success_ts'),
                      'last_stage': stage, 'last_error_type': etype, 'last_error_message': emsg,
                      'long_term_unreachable': bool(long_term)})
    rec = {'ts': ts, 'kind': 'probe_error', 'stage': stage, 'error_type': etype,
           'error_message': emsg, 'attempts': n_attempts, 'consecutive_failures': consecutive,
           'first_failure_ts': first, 'long_term_unreachable': bool(long_term)}
    with open(EVID, 'a', encoding='utf-8') as f:
        f.write(json.dumps(rec, ensure_ascii=False) + '\n')
    return rec


def _episodes(payload: dict, field: str) -> list[dict]:
    from recorder.cli import numeric_episode
    if not isinstance(payload, dict) or payload.get('errors'):
        raise ValueError('GRAPHQL_QUERY_FAILED')
    data = payload.get('data')
    page = data.get(field) if isinstance(data, dict) else None
    edges = page.get('edges') if isinstance(page, dict) else None
    if not isinstance(edges, list):
        raise ValueError('GRAPHQL_INVALID_PAGE')
    nodes = []
    for edge in edges:
        node = edge.get('node') if isinstance(edge, dict) else None
        try:
            if not isinstance(node, dict) or numeric_episode(node.get('id')) <= 0:
                raise ValueError
            if field in ('episodes', 'scheduledEpisodes'):
                stamp = node.get('startedAt' if field == 'episodes' else 'startsAt')
                if not isinstance(stamp, str) or not stamp or not parse_ts(stamp).tzinfo:
                    raise ValueError
        except (ValueError, TypeError, OverflowError):
            raise ValueError('GRAPHQL_INVALID_EPISODE') from None
        nodes.append(node)
    return nodes


def _read_response(response) -> bytes:
    try:
        if response.status != 200:
            raise ValueError('UNSUCCESSFUL_RESPONSE')
        return response.read()
    finally:
        close = getattr(response, 'close', None)
        if close is not None:
            close()


def probe_or_record(op, idt, *, db_path=None):
    q = ('{ onAirEpisodes: episodes(liveStatus: ON_AIR, first: 5) '
         '{ edges { node { id title startedAt liveStreamings { streamingType streamingUrl } } } } '
         'scheduledEpisodes: episodes(liveStatus: SCHEDULED, orderBy:{orderDirection: ASC, episodeOrderField: STARTS_AT}, first: 8) '
         '{ edges { node { id title startsAt } } } }')
    try:
        d = gql(op, idt, q)
        on_air = _episodes(d, 'onAirEpisodes')
        scheduled = _episodes(d, 'scheduledEpisodes')
    except Exception as exc:
        return _failed('graphql', exc)

    if len(on_air) >= 5 or len(scheduled) >= 8:
        print(f'LIST_TRUNCATED on_air={len(on_air)} scheduled={len(scheduled)}')

    if not on_air:
        now = datetime.datetime.now(datetime.timezone.utc)
        soon = []
        for n in scheduled:
            s = parse_ts(n['startsAt'])
            delta = (s - now).total_seconds() / 60.0
            if -15 <= delta <= 15:
                soon.append((n.get('title'), s.astimezone(JST).strftime('%H:%M JST'), round(delta)))
        if soon:
            for t, hm, dl in soon[:3]:
                print(f'STARTING_SOON {t} @ {hm} (delta {dl}min)')
            return 0
        print('NO_LIVE')
        return 0

    # SQLite is authoritative (D3A): SEEN is not a successful recording.
    l_kind, status, l_err = ledger_status_detail(db_path)
    if l_kind == 'unreadable':
        print(f'LEDGER_UNREADABLE {l_err}')
        return _failed('ledger', RuntimeError(f'LEDGER_UNREADABLE: {l_err}'))
    tested_ids = {nid for nid, rec in status.items() if rec.get('active') or rec.get('result')}
    new = [n for n in on_air if _numeric_id(n['id']) not in tested_ids]
    if not new:
        print('LIVE_ALREADY_TESTED', len(on_air))
        return 0

    failure = None
    for n in new:
        try:
            streams = n.get('liveStreamings')
            if not isinstance(streams, list):
                raise ValueError('INVALID_STREAMS')
            pick = next((s for s in streams if isinstance(s, dict)
                         and isinstance(s.get('streamingUrl'), str) and s['streamingUrl'].startswith('https://')), None)
            if not pick:
                raise ValueError('MISSING_STREAM_URL')
            req = urllib.request.Request(pick['streamingUrl'], headers={'User-Agent': UA})
            body = _read_response(op.open(req, timeout=30))
            lines = body.decode('utf-8-sig').splitlines()
            if not lines or lines[0].strip() != '#EXTM3U':
                raise ValueError('INVALID_PLAYLIST')
        except Exception as exc:
            # Count a failed round once, without suppressing other valid windows.
            failure = RuntimeError('PLAYLIST_UNAVAILABLE: ' + type(exc).__name__)
            continue
        rec = {'ts': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
               'window_key': n['id'], 'episode_id': n['id'], 'title': n.get('title'),
               'started_at': n.get('startedAt'), 'streaming_type': pick.get('streamingType'),
               'probe': {'status': 200, 'bytes': len(body), 'endlist': '#EXT-X-ENDLIST' in lines,
                         'key_tag': any(line.startswith('#EXT-X-KEY') for line in lines),
                         'map_tag': any(line.startswith('#EXT-X-MAP') for line in lines),
                         'target_duration': next((line for line in lines if line.startswith('#EXT-X-TARGETDURATION:')
                                                  and line.partition(':')[2].isdigit()), None)}}
        with open(EVID, 'a', encoding='utf-8') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
        mark_tested(n['id'], 'SEEN', note='probe only')
        print('NEW_WINDOW', n.get('title'), '| probe_status', rec['probe']['status'])
    return _failed('playlist', failure) if failure else 0


def _failed(stage, exc):
    try:
        if isinstance(exc, ProbeNetworkFailure):
            rec = record_probe_error(exc.stage, exc.cause, attempts=exc.attempts)
        else:
            rec = record_probe_error(stage, exc)
    except (OSError, RuntimeError, ValueError, TypeError) as storage:
        print(f'PROBE_ERROR stage={stage} PROBE_STORAGE_ERROR {type(storage).__name__}')
        return 1
    print(f'PROBE_ERROR stage={rec["stage"]} {rec["error_type"]}: {rec["error_message"]} attempts={rec["attempts"]}')
    return 1


def _episodes_page(payload: dict, field: str) -> tuple[list[dict], bool, str | None, bool]:
    """Parse GraphQL connection page -> (nodes, has_next_page, end_cursor, has_valid_page_info)."""
    nodes = _episodes(payload, field)
    page = payload.get('data', {}).get(field, {})
    pinfo = page.get('pageInfo') if isinstance(page, dict) else None
    if isinstance(pinfo, dict) and isinstance(pinfo.get('hasNextPage'), bool):
        has_next = pinfo['hasNextPage']
        raw_cur = pinfo.get('endCursor')
        cursor = str(raw_cur) if isinstance(raw_cur, str) and raw_cur else None
        return nodes, has_next, cursor, True
    return nodes, False, None, False


def coverage(op, idt, *, db_path=None, max_pages: int = 10):
    """今日（北京日期）覆盖对账：分页跨过当日边界，区分覆盖通过(0)、缺口/失败/截断(2)与查询错误(1)。"""
    BJ = datetime.timezone(datetime.timedelta(hours=8))
    now_bj = datetime.datetime.now(BJ)
    now_jst = now_bj.astimezone(JST)
    date_bj = now_bj.strftime('%Y-%m-%d')
    today_bj = now_bj.date()

    page_size = 60
    episodes: list[dict] = []
    seen_ids: set[int] = set()
    seen_cursors: set[str] = set()
    cursor: str | None = None
    pages_fetched = 0
    truncated = False
    crossed_day_boundary = False
    out_of_order = False
    prev_ts: datetime.datetime | None = None

    while pages_fetched < max(1, int(max_pages)):
        after_clause = f', after: {json.dumps(cursor)}' if cursor else ''
        q = (
            f'{{ episodes(liveStatus: ENDED, first: {page_size}{after_clause}, '
            'orderBy:{orderDirection: DESC, episodeOrderField: STARTED_AT}) '
            '{ pageInfo { hasNextPage endCursor } edges { node { id title startedAt endedAt } } } }'
        )
        try:
            page_nodes, has_next, end_cursor, has_page_info = _episodes_page(gql(op, idt, q), 'episodes')
        except Exception as exc:
            return _failed('graphql', exc)
        pages_fetched += 1
        oldest_date = None
        for node in page_nodes:
            nid = _numeric_id(node['id'])
            if nid not in seen_ids:
                seen_ids.add(nid)
                episodes.append(node)
            ts = parse_ts(node.get('startedAt'))
            if ts:
                if prev_ts is not None and ts > prev_ts:
                    out_of_order = True
                prev_ts = ts
                d = ts.astimezone(BJ).date()
                if oldest_date is None or d < oldest_date:
                    oldest_date = d
        if not out_of_order and oldest_date is not None and oldest_date < today_bj:
            crossed_day_boundary = True
            break
        if has_page_info:
            if not has_next:
                break
            if not end_cursor or end_cursor in seen_cursors:
                truncated = True
                break
            seen_cursors.add(end_cursor)
            cursor = end_cursor
        else:
            # Server/mock omitted valid pageInfo: a full page whose oldest item is still today (or out-of-order) cannot prove completeness.
            if len(page_nodes) >= page_size or out_of_order:
                truncated = True
            break
    else:
        if not crossed_day_boundary:
            truncated = True

    if out_of_order:
        truncated = True

    if truncated:
        print(f'LIST_TRUNCATED ended={len(episodes)} pages={pages_fetched}')

    l_kind, l_status, l_err = ledger_status_detail(db_path)
    if l_kind == 'unreadable':
        print(f'LEDGER_UNREADABLE {l_err}')
        return _failed('ledger', RuntimeError(f'LEDGER_UNREADABLE: {l_err}'))
    by_id = {nid: rec['result'] for nid, rec in l_status.items() if rec.get('result')}

    rows = []
    for n in episodes:
        s = parse_ts(n.get('startedAt'))
        if not s or s.astimezone(BJ).date() != today_bj:
            continue
        nid = _numeric_id(n['id'])
        result = by_id.get(nid)
        if result == 'VERIFIED':
            cls = 'TESTED_OK'
        elif result in ('PARTIAL', 'FAILED', 'UNKNOWN'):
            cls = 'TESTED_FAILED'
        else:
            cls = 'NEVER_TESTED'
        rows.append((s.astimezone(BJ).strftime('%H:%M'), n.get('title'), cls, result))

    total = len(rows)
    ok = sum(1 for r in rows if r[2] == 'TESTED_OK')
    failed = sum(1 for r in rows if r[2] == 'TESTED_FAILED')
    never = sum(1 for r in rows if r[2] == 'NEVER_TESTED')

    print(f'DATE_BJ={date_bj} NOW_BJ={now_bj.strftime("%Y-%m-%d %H:%M")} NOW_JST={now_jst.strftime("%Y-%m-%d %H:%M")} TOTAL_TODAY={total}')
    for hm, title, cls, result in rows:
        print(f'  {hm} {cls:<13} result={result or "-"} {title}')

    if truncated:
        print(f'COVERAGE_INCOMPLETE truncated=true total={total} ok={ok} failed={failed} never_tested={never}')
        return 2
    if total == 0:
        print('COVERAGE_ZERO_EPISODES')
        return 0
    if never > 0:
        print(f'COVERAGE_GAP never_tested={never} failed={failed} ok={ok}')
        return 2
    if failed > 0:
        print(f'COVERAGE_WITH_FAILURES never_tested=0 failed={failed} ok={ok}')
        return 2
    print(f'COVERAGE_OK total={total} ok={ok}')
    return 0


def main():
    from recorder import cli
    # Existing calls remain passive. Only an explicit allowlist starts recording.
    if '--record' in sys.argv:
        rest = [arg for arg in sys.argv[1:] if arg != '--record']
        config = []
        if '--config' in rest:
            i = rest.index('--config')
            config = rest[i:i + 2]
            del rest[i:i + 2]
        return cli.main(config + ['monitor-once'] + rest)
    import argparse
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument('--config', default=cli.ROOT / 'recorder' / 'config.toml')
    parser.add_argument('--coverage', action='store_true')
    args = parser.parse_args()
    try:
        cfg = cli.load_config(args.config)
        db_path = cli._media_root(cfg) / '.natslive' / 'recorder.sqlite'
        op = urllib.request.build_opener()
        tm = cli.make_tokens(cfg, refresh_attempts=1)
        idt, _ = retry_network('token_refresh', tm.get_valid_id_token)
        check = coverage if args.coverage else probe_or_record
        rc = check(op, idt, db_path=db_path)
        if rc == 0:
            note_probe_success()
        elif rc == 2:
            try:
                note_probe_success()
            except (OSError, RuntimeError, ValueError) as state_exc:
                print(f'PROBE_STATE_WARN {type(state_exc).__name__}', file=sys.stderr)
        return rc
    except (OSError, RuntimeError) as exc:
        if isinstance(exc, ProbeNetworkFailure):
            return _failed(exc.stage, exc)
        return _failed('probe', exc)
    except Exception as exc:
        return _failed('probe', exc)


if __name__ == '__main__':
    sys.exit(main())
