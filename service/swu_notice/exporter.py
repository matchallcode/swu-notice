import json
import os
import stat
import tempfile
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime
from html import escape
from urllib.parse import urlencode, urlsplit

from .analyzer import CATEGORIES
from .audience import normalize_audience_profile
from .competitions import build_competitions_payload, competitions_calendar, load_catalog
from .config import SHANGHAI, now
from .fetcher import CIS_COLLEGE, filter_vsb_query, public_campus_url
from .storage import CAMPUS_ONLY, PRIVATE_ONLY, PUBLIC, visibility_level

INDEX_FIELDS = ('id', 'title', 'published_at', 'source_id', 'source_name', 'source_type', 'college')
PUBLIC_FIELDS = ('category', 'audience', 'deadline', 'event_date', 'summary')
RESTRICTED_DESCRIPTION = '校内限定通知，请经校园网或 aTrust VPN 访问学校原文'


def restricted_link(url):
    parsed = urlsplit((url or '').strip())
    host = (parsed.hostname or '').lower()
    if parsed.scheme not in ('http', 'https') or parsed.username or parsed.password or not (
        host == 'swu.edu.cn' or host.endswith('.swu.edu.cn')
    ):
        return 'https://www.swu.edu.cn/tzgg.htm'
    query = filter_vsb_query(parsed.query) if parsed.path.lower().endswith('.jsp') else []
    return parsed._replace(netloc=host, query=urlencode(query), fragment='').geturl()


def public_notice(row):
    visibility = visibility_level(row)
    if visibility == PRIVATE_ONLY:
        return None
    restricted = visibility == CAMPUS_ONLY or bool(row['detail_pending'])
    fields = {key: row[key] for key in INDEX_FIELDS}
    if not restricted:
        fields.update((key, row.get(key)) for key in PUBLIC_FIELDS)
        fields['notice_kind'] = (
            row['notice_kind'] if 'notice_kind' in row.keys() and row['notice_kind'] else 'upcoming'
        )
        if fields['notice_kind'] == 'report' or _calendar_start(fields['event_date']) is None:
            fields['event_date'] = None
        try:
            profile = normalize_audience_profile(json.loads(row.get('audience_profile') or 'null'))
        except (ValueError, TypeError):
            profile = None
        if profile is not None:
            fields['audience_profile'] = profile
        summary_source = row['summary_source'] if 'summary_source' in row.keys() else ''
        fields['ai_summary'] = (summary_source == 'ai' and bool(row['summary']))
    if restricted:
        stored_public = row['public_url']
        target = stored_public or row['url']
        if stored_public:
            pub_parts = urlsplit(stored_public)
            if pub_parts.path.lower().endswith('.jsp') and not pub_parts.query:
                recomputed = public_campus_url(row['url'])
                rec_parts = urlsplit(recomputed)
                if (rec_parts.scheme == pub_parts.scheme.lower()
                        and (rec_parts.hostname or '').lower() == (pub_parts.hostname or '').lower()
                        and rec_parts.path == pub_parts.path
                        and rec_parts.query):
                    target = recomputed
        url = restricted_link(target)
    else:
        url = row['url']
    return {**fields, 'url': url, 'visibility': CAMPUS_ONLY if restricted else PUBLIC, 'campus_only': restricted}


def rss(notices):
    root = ET.Element('rss', version='2.0')
    channel = ET.SubElement(root, 'channel')
    ET.SubElement(channel, 'title').text = '西南大学通知聚合'
    ET.SubElement(channel, 'link').text = safe_base_url(os.getenv('PUBLIC_BASE_URL')) or 'https://www.swu.edu.cn/tzgg.htm'
    ET.SubElement(channel, 'description').text = '西南大学通知索引。请以学校官网为准。'
    ET.SubElement(channel, 'language').text = 'zh-CN'
    for notice in notices:
        item = ET.SubElement(channel, 'item')
        ET.SubElement(item, 'title').text = notice['title']
        ET.SubElement(item, 'link').text = notice['url']
        ET.SubElement(item, 'guid', isPermaLink='false').text = notice['id']
        if notice['published_at']:
            try:
                published = datetime.fromisoformat(notice['published_at']).replace(tzinfo=SHANGHAI)
            except (ValueError, TypeError):
                published = None
            if published is not None:
                ET.SubElement(item, 'pubDate').text = format_datetime(published)
        # RSS descriptions are rendered as HTML after the XML is decoded.
        ET.SubElement(item, 'description').text = (
            RESTRICTED_DESCRIPTION if notice['campus_only'] else escape(notice['summary'] or '')
        )
    return ET.tostring(root, encoding='utf-8', xml_declaration=True)


def ical_text(value):
    return value.replace('\\', '\\\\').replace('\r\n', '\n').replace('\r', '\n').replace(
        '\n', '\\n').replace(';', '\\;').replace(',', '\\,')


def fold(line):
    segments, segment = [], ''
    size = 0
    for char in line:
        length = len(char.encode())
        if size + length > 75:
            segments.append(segment)
            segment, size = ' ', 1
        segment += char
        size += length
    return '\r\n'.join([*segments, segment])


def _calendar_start(value):
    """Return the Shanghai day and iCalendar time properties for a stored date."""
    if not isinstance(value, str):
        return None
    try:
        if len(value) == 10:
            day = date.fromisoformat(value)
            return day, [f'DTSTART;VALUE=DATE:{day:%Y%m%d}',
                         f'DTEND;VALUE=DATE:{day + timedelta(days=1):%Y%m%d}']
        instant = datetime.fromisoformat(value)
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=SHANGHAI)
        day = instant.astimezone(SHANGHAI).date()
        instant = instant.astimezone(timezone.utc)
        return day, [f'DTSTART:{instant:%Y%m%dT%H%M%SZ}']
    except (ValueError, OverflowError):
        return None


def calendar(notices):
    lines = ['BEGIN:VCALENDAR', 'VERSION:2.0', 'PRODID:-//MatchAll//SWU Notice//ZH', 'CALSCALE:GREGORIAN']
    stamp = now().astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    for notice in notices:
        if (visibility_level(notice) != PUBLIC or notice.get('detail_pending')
                or notice.get('notice_kind') == 'report'):
            continue
        deadline = _calendar_start(notice.get('deadline'))
        event = _calendar_start(notice.get('event_date'))
        if event and deadline and event[0] == deadline[0]:
            event = None
        title = ical_text(notice['title'])
        for entry, suffix, category, summary in (
            (deadline, '', '截止', title),
            (event, '-event', '活动日程', '[活动] ' + title),
        ):
            if entry is None:
                continue
            lines.extend([
                'BEGIN:VEVENT', f"UID:{notice['id']}{suffix}@swu-notice", f'DTSTAMP:{stamp}', *entry[1],
                f'SUMMARY:{summary}', f'CATEGORIES:{category}', f"URL:{notice['url']}", 'END:VEVENT',
            ])
    lines.append('END:VCALENDAR')
    return ('\r\n'.join(map(fold, lines)) + '\r\n').encode()


def atomic_write(path, payload):
    previous = None
    if path.name in ('notices.json', 'sources.json', 'competitions.json'):
        try:
            info = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISREG(info.st_mode):
                previous = info.st_mtime_ns // 1_000_000_000
                mode_ok = os.name == 'nt' or stat.S_IMODE(info.st_mode) == 0o644
                if mode_ok and info.st_size == len(payload) and path.read_bytes() == payload:
                    return

    handle = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temporary_path = handle.name
    try:
        with handle:
            handle.write(payload)
        # Nginx uses whole-second mtime and size for static ETags. Advance even
        # across size changes so A -> B -> C cannot reuse A's validator for C.
        if previous is not None:
            current = os.stat(temporary_path)
            if current.st_mtime_ns // 1_000_000_000 <= previous:
                os.utime(temporary_path, ns=(current.st_atime_ns, (previous + 1) * 1_000_000_000))
        os.chmod(temporary_path, 0o644)
        os.replace(temporary_path, path)
    finally:
        if os.path.exists(temporary_path):
            os.unlink(temporary_path)


def safe_base_url(value):
    try:
        value = (value or '').strip().rstrip('/')
        parts = urlsplit(value)
        if (parts.scheme in ('http', 'https') and parts.hostname and parts.username is None
                and not parts.query and not parts.fragment and parts.port != 0
                and not any(c.isspace() or c in '<>"\\' for c in value)):
            return value
    except ValueError:
        pass
    return ''


def local_time(value):
    instant = datetime.fromisoformat(value)
    return instant.astimezone(SHANGHAI) if instant.tzinfo else instant.replace(tzinfo=SHANGHAI)


def agent_index(rows, notices, sources, generated_at, *, base_url='', mcp_enabled=False):
    base = safe_base_url(base_url)
    start = local_time(generated_at)
    fetched = {r['id']: local_time(r['fetched_at']) for r in rows}
    recent = sorted(notices, key=lambda n: fetched[n['id']], reverse=True)[:100]
    upcoming = []
    for notice in notices:
        if notice['visibility'] != PUBLIC or notice['notice_kind'] == 'report':
            continue
        times = []
        for field in ('deadline', 'event_date'):
            value = notice.get(field)
            if _calendar_start(value):
                target = local_time(value + 'T23:59:59' if field == 'deadline' and len(value) == 10 else value)
                if start <= target <= start + timedelta(days=30):
                    times.append(target)
        if times:
            upcoming.append((min(times), notice))
    upcoming.sort(key=lambda entry: entry[0])
    aliases = {'计信', '计信学院', '软件学院', '计算机与信息科学学院'}
    colleges = {n['college'].strip() for n in notices + sources if n.get('college')}
    restricted = sum(n['campus_only'] for n in notices)
    return json.dumps({
        'schema_version': 1, 'generated_at': generated_at, 'public_base_url': base,
        **({'mcp_url': base + '/mcp'} if mcp_enabled and base else {}),
        'visibility_policy': {'public': 'structured', 'campus_only': 'index_only'},
        'stats': {'total': len(notices), 'public': len(notices) - restricted,
                  'campus_only': restricted, 'active_sources': len(sources),
                  'upcoming_deadlines_14d': sum(t <= start + timedelta(days=14) for t, _ in upcoming)},
        'categories': CATEGORIES,
        'colleges': sorted({CIS_COLLEGE if c in aliases else c for c in colleges}),
        'upcoming_deadlines': [n for _, n in upcoming],
        'recent_notices': [dict(n, indexed_at=fetched[n['id']].isoformat(timespec='seconds')) for n in recent],
    }, ensure_ascii=False).encode()


def llms_txt(base_url='', *, mcp_enabled=False):
    raw_base = safe_base_url(base_url)
    base = raw_base or 'https://example.org'
    lines = ['# 西南大学通知索引', '非官方服务，时间与要求请以学校原文为准。',
             'public 提供结构化信息；campus_only 仅索引，请通过校园网或 aTrust VPN 查看原文。']
    for name in ('agent-index.json', 'notices.json', 'sources.json', 'competitions.json',
                 'metadata.json', 'rss.xml', 'ddl.ics', 'competitions.ics'):
        lines.append(f'- {base}/data/{name}')
    if mcp_enabled and raw_base:
        lines.append(f'- Remote MCP: {raw_base}/mcp')
    lines += ['git clone https://github.com/matchallcode/swu-notice.git',
              'cd swu-notice/agent && npm ci && npm run build',
              f'node dist/cli.mjs search --base-url {base} --json',
              f'node dist/cli.mjs mcp --base-url {base}']
    return ('\n'.join(lines) + '\n').encode()


def export(storage, sources, directory, *, catalog=None):
    directory.mkdir(parents=True, exist_ok=True)
    private_sources = {source['id'] for source in sources if visibility_level(source) == PRIVATE_ONLY}
    # Serialize publication so a stale snapshot cannot overwrite a newer one.
    with storage.connect(write=True) as db:
        rows, states = storage.public_snapshot(db, private_sources=private_sources)
        notices = [notice for row in rows if (notice := public_notice(row)) is not None]
        index = [{**{key: source.get(key) for key in ('id', 'name', 'type', 'college')},
                  'last_ok_at': states.get(source['id'])} for source in sources
                 if source.get('enabled', True) and source['id'] not in private_sources]
        files = {
            'notices.json': json.dumps(notices, ensure_ascii=False, separators=(',', ':')).encode(),
            'sources.json': json.dumps(index, ensure_ascii=False, separators=(',', ':')).encode(),
            'rss.xml': rss(notices),
            'ddl.ics': calendar(notices),
        }
        for name, payload in files.items():
            atomic_write(directory / name, payload)
        generated_at = now().astimezone(timezone.utc).isoformat(timespec='seconds')
        base = safe_base_url(os.getenv('PUBLIC_BASE_URL'))
        enabled = os.getenv('PUBLIC_MCP_ENABLED', '').strip().lower() == 'true'
        atomic_write(directory / 'agent-index.json',
                     agent_index(rows, notices, index, generated_at, base_url=base, mcp_enabled=enabled))
        atomic_write(directory / 'llms.txt', llms_txt(base, mcp_enabled=enabled))
        active_catalog = catalog if catalog is not None else load_catalog()
        comp_rows = storage.competition_notice_snapshot(db, days=365, private_sources=private_sources)
        comp_states = storage.competition_states(db)
        comp_payload = build_competitions_payload(active_catalog, comp_rows, comp_states, generated_at=generated_at)
        atomic_write(directory / 'competitions.json',
                     json.dumps(comp_payload, ensure_ascii=False, separators=(',', ':')).encode())
        atomic_write(directory / 'competitions.ics', competitions_calendar(comp_payload))
        atomic_write(directory / 'metadata.json', json.dumps({'generated_at': generated_at}).encode())
