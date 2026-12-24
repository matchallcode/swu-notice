import io
import json
import os
import sqlite3
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

from unittest.mock import Mock, patch

import httpx
from openai import APITimeoutError

from swu_notice.analyzer import analysis
from swu_notice.cli import backfill_summaries, collect, main, reclassify_public_notices
from swu_notice.config import Settings, now
from swu_notice.exporter import RESTRICTED_DESCRIPTION, atomic_write, calendar, export, public_notice, restricted_link, rss
from swu_notice.fetcher import FetchResult
from swu_notice.storage import SCHEMA, VISIBILITY_COLUMN, Storage


SOURCE = {'id': 'swu-main', 'name': '西南大学', 'type': 'school', 'proxy': 'private-proxy',
          'session_name': 'private-session', 'url': 'https://www.swu.edu.cn/tzgg.htm'}


class ExportTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        directory = Path(self.temporary.name)
        self.storage = Storage(directory / 'private')
        self.output = directory / 'public'

    def record(self, title, url, **extra):
        return {'title': title, 'url': url, 'published_at': now().date().isoformat(),
                **analysis(True, 85, '教务培养'), **extra}

    @patch.dict(os.environ, PUBLIC_BASE_URL='https://swu.example.edu/', PUBLIC_MCP_ENABLED='')
    def test_agent_discovery(self):
        soon = (now().date() + timedelta(days=2)).isoformat()
        self.storage.record_source(SOURCE, [
            self.record('公开', 'https://swu.edu.cn/a', deadline=soon),
            self.record('校内', 'https://swu.edu.cn/b', campus_only=True, deadline=soon, summary='secret'),
            self.record('报道', 'https://swu.edu.cn/c', notice_kind='report', deadline=soon),
        ])
        for enabled in (False, True):
            os.environ['PUBLIC_MCP_ENABLED'] = str(enabled)
            export(self.storage, [SOURCE], self.output)
            data = json.loads((self.output / 'agent-index.json').read_bytes())
            text = (self.output / 'llms.txt').read_text(encoding='utf-8')
            self.assertEqual(data['schema_version'], 1)
            self.assertEqual(data['public_base_url'], 'https://swu.example.edu')
            self.assertEqual(data['stats'], dict(total=3, public=2, campus_only=1,
                                                active_sources=1, upcoming_deadlines_14d=1))
            self.assertEqual([n['title'] for n in data['upcoming_deadlines']], ['公开'])
            original = json.loads((self.output / 'notices.json').read_bytes())
            for row in data['recent_notices']:
                self.assertEqual(datetime.fromisoformat(row.pop('indexed_at')).microsecond, 0)
                self.assertIn(row, original)
                if row['campus_only']:
                    self.assertEqual(len(row), 10)
            self.assertNotIn('secret', str(data))
            for token in (
                'https://swu.example.edu/data/agent-index.json',
                'https://swu.example.edu/data/competitions.json',
                'https://swu.example.edu/data/competitions.ics',
                'campus_only',
                '非官方',
            ):
                self.assertIn(token, text)
            self.assertEqual('/mcp' in text, enabled)
            self.assertEqual(data.get('mcp_url'), 'https://swu.example.edu/mcp' if enabled else None)
        with patch.dict(os.environ, PUBLIC_BASE_URL='', PUBLIC_MCP_ENABLED='true'):
            export(self.storage, [SOURCE], self.output)
            no_base = json.loads((self.output / 'agent-index.json').read_bytes())
            no_base_llms = (self.output / 'llms.txt').read_text(encoding='utf-8')
            self.assertNotIn('mcp_url', no_base)
            self.assertNotIn('/mcp', no_base_llms)

    def test_public_json_is_compact_and_unchanged_indexes_are_not_replaced(self):
        self.storage.record_source(SOURCE, [
            self.record('公开通知', 'https://swu.edu.cn/a'),
            self.record('校内通知', 'https://swu.edu.cn/b', campus_only=True, summary='private-body'),
        ])
        export(self.storage, [SOURCE], self.output)
        indexes = [self.output / name for name in ('notices.json', 'sources.json')]
        for path in indexes:
            data = path.read_bytes()
            self.assertEqual(data, json.dumps(json.loads(data), ensure_ascii=False, separators=(',', ':')).encode())
            self.assertNotIn(b'private-', data)
            os.utime(path, (1000000000, 1000000000))
        with patch('swu_notice.exporter.os.replace', wraps=os.replace) as replace:
            export(self.storage, [SOURCE], self.output)
        replaced = [call.args[1] for call in replace.call_args_list]
        self.assertEqual(replaced[-1], self.output / 'metadata.json')
        for path in indexes:
            self.assertNotIn(path, replaced)
            self.assertEqual(path.stat().st_mtime, 1000000000)

    def test_public_json_replacements_advance_nginx_validator_even_with_equal_size(self):
        self.output.mkdir()
        path = self.output / 'notices.json'
        atomic_write(path, b'[1]')
        # Simulate two more publications before the previous mtime second ends.
        previous = int(path.stat().st_mtime) + 5
        os.utime(path, (previous, previous))
        for data in (b'[2]', b'[3]'):
            atomic_write(path, data)
            self.assertEqual(path.read_bytes(), data)
            self.assertGreater(int(path.stat().st_mtime), previous)
            previous = int(path.stat().st_mtime)
        with patch('swu_notice.exporter.os.replace', side_effect=OSError), self.assertRaises(OSError):
            atomic_write(path, b'[4]')
        self.assertEqual(path.read_bytes(), b'[3]')
        self.assertEqual(list(self.output.iterdir()), [path])

    def test_export_timestamp_updates_only_after_all_public_files_succeed(self):
        first = datetime(2026, 12, 10, 12, 34, 56, tzinfo=timezone.utc)
        second = first + timedelta(hours=1)
        metadata = self.output / 'metadata.json'
        with patch('swu_notice.exporter.now', return_value=first):
            export(self.storage, [SOURCE], self.output)
        self.assertEqual(json.loads(metadata.read_bytes()), {'generated_at': '2026-12-10T12:34:56+00:00'})

        def fail_source_write(path, value):
            if path.name == 'sources.json':
                raise OSError('disk error')
            atomic_write(path, value)

        with patch('swu_notice.exporter.now', return_value=second), \
             patch('swu_notice.exporter.atomic_write', side_effect=fail_source_write), self.assertRaises(OSError):
            export(self.storage, [SOURCE], self.output)
        self.assertEqual(json.loads(metadata.read_bytes()), {'generated_at': '2026-12-10T12:34:56+00:00'})

    def test_agent_day_boundaries_and_aliases(self):
        from swu_notice.exporter import agent_index
        stamp = '2026-12-13T12:00:00+08:00'
        items = [dict(id='n', visibility='public', campus_only=False, notice_kind='upcoming',
                      college='计信学院', event_date='2026-12-13')]
        data = json.loads(agent_index([dict(id='n', fetched_at=stamp)], items, [{'college': '软件学院'}], stamp))
        self.assertEqual(data['upcoming_deadlines'], [])
        self.assertEqual(data['colleges'], ['计算机与信息科学学院 / 软件学院'])

    def test_public_formats_share_campus_allowlist(self):
        restricted = self.record('校内公告', 'https://www.swu.edu.cn/content_tz.jsp?wbnewsid=25&token=private-token',
                                 campus_only=True, body_text='private-body', summary='private-summary',
                                 ai_reason='private-reason', deadline='2099-01-02')
        gjc_restricted = self.record(
            '出国公示',
            'https://gjc.swu.edu.cn/wzc_nr.jsp?urltype=news.NewsContentUrl&wbtreeid=1114&wbnewsid=7240&token=private-token',
            campus_only=True, body_text='private-gjc-body', summary='private-gjc-summary',
        )
        public = self.record('公共报名, ' + '测试' * 24, 'https://www.swu.edu.cn/info/1/2.htm',
                             notice_kind='publicity', summary='公开摘要', summary_source='ai',
                             deadline='2099-02-02 17:00')
        undated_deadline = self.record('开放日', 'https://www.swu.edu.cn/info/1/3.htm',
                                       summary='规则摘要', summary_source='rule', deadline='2099-03-01')
        pending = self.record('待确认', 'https://www.swu.edu.cn/info/1/4.htm',
                              detail_pending=True, notice_kind='report', summary='private-pending')
        old = self.record('过期旧通知', 'https://www.swu.edu.cn/info/1/5.htm',
                          published_at=(now().date() - timedelta(days=181)).isoformat())
        disabled = {**SOURCE, 'id': 'disabled', 'enabled': False}
        self.storage.record_source(SOURCE, [restricted, gjc_restricted, public, undated_deadline, pending, old])
        export(self.storage, [SOURCE, disabled], self.output)
        notices = {row['title']: row for row in json.loads((self.output / 'notices.json').read_bytes())}
        self.assertEqual(set(notices['校内公告']), {'id', 'title', 'published_at', 'source_id', 'source_name',
                                                 'source_type', 'college', 'url', 'campus_only', 'visibility'})
        self.assertEqual(set(notices['待确认']), {'id', 'title', 'published_at', 'source_id', 'source_name',
                                               'source_type', 'college', 'url', 'campus_only', 'visibility'})
        self.assertEqual(notices['校内公告']['visibility'], 'campus_only')
        self.assertEqual(notices['出国公示']['visibility'], 'campus_only')
        self.assertEqual(
            notices['出国公示']['url'],
            'https://gjc.swu.edu.cn/wzc_nr.jsp?urltype=news.NewsContentUrl&wbtreeid=1114&wbnewsid=7240',
        )
        self.assertEqual(notices['待确认']['visibility'], 'campus_only')
        self.assertEqual(notices[public['title']]['visibility'], 'public')
        self.assertEqual(notices[public['title']]['notice_kind'], 'publicity')
        self.assertEqual(notices['开放日']['notice_kind'], 'upcoming')
        self.assertTrue(notices['待确认']['campus_only'])
        self.assertEqual(notices['校内公告']['url'], 'https://www.swu.edu.cn/content_tz.jsp?wbnewsid=25')
        self.assertEqual(notices[public['title']]['summary'], '公开摘要')
        self.assertTrue(notices[public['title']]['ai_summary'])
        self.assertFalse(notices['开放日']['ai_summary'])
        self.assertNotIn('ai_summary', notices['校内公告'])
        self.assertNotIn('notice_kind', notices['校内公告'])
        self.assertNotIn('notice_kind', notices['待确认'])
        self.assertNotIn('过期旧通知', notices)

        sources = json.loads((self.output / 'sources.json').read_bytes())
        self.assertEqual(len(sources), 1)
        self.assertEqual(set(sources[0]), {'id', 'name', 'type', 'college', 'last_ok_at'})
        self.assertTrue(sources[0]['last_ok_at'])

        descriptions = {item.findtext('title'): item.findtext('description')
                        for item in ET.parse(self.output / 'rss.xml').findall('channel/item')}
        self.assertEqual(descriptions['校内公告'], RESTRICTED_DESCRIPTION)
        self.assertEqual(descriptions[public['title']], '公开摘要')
        calendar = (self.output / 'ddl.ics').read_bytes()
        self.assertTrue(calendar.startswith(b'BEGIN:VCALENDAR\r\n'))
        self.assertTrue(calendar.endswith(b'END:VCALENDAR\r\n'))
        self.assertEqual(calendar.count(b'BEGIN:VEVENT\r\n'), 2)
        self.assertIn(b'DTSTART:20990202T090000Z', calendar)
        self.assertIn(b'DTSTART;VALUE=DATE:20990301', calendar)
        self.assertIn(b'DTEND;VALUE=DATE:20990302', calendar)
        self.assertIn(b'\\,', calendar)
        self.assertTrue(all(len(line) <= 75 for line in calendar.split(b'\r\n')))
        for filename in ('notices.json', 'sources.json', 'rss.xml', 'ddl.ics'):
            body = (self.output / filename).read_bytes()
            self.assertNotIn(b'private-', body)
            self.assertNotIn(b'body_text', body)
            self.assertNotIn(b'ai_reason', body)
            if os.name == 'posix':
                self.assertEqual((self.output / filename).stat().st_mode & 0o777, 0o644)

    def test_pending_can_resolve_but_confirmed_campus_cannot_be_downgraded(self):
        url = 'https://www.swu.edu.cn/info/1/2.htm'
        stub = self.record('通知', url, detail_pending=True)
        self.storage.record_source(SOURCE, [stub])
        self.assertNotIn(url, self.storage.known_urls())
        self.storage.record_source(SOURCE, [self.record('通知', url, summary='经确认的公开摘要')])
        self.assertIs(self.storage.known_urls()[url], False)
        self.storage.record_source(SOURCE, [{'url': url, 'campus_only': True, 'metadata_only': True}])
        self.storage.record_source(SOURCE, [self.record('通知', url, summary='经确认的公开摘要')])
        self.assertIs(self.storage.known_urls()[url], True)
        export(self.storage, [SOURCE], self.output)
        [notice] = json.loads((self.output / 'notices.json').read_bytes())
        self.assertTrue(notice['campus_only'])
        self.assertNotIn('summary', notice)

    def test_private_rows_and_source_index_never_enter_public_exports(self):
        dingtalk = {'id': 'private-source-id', 'name': 'private-source-name', 'type': 'dingtalk'}
        feishu = {'id': 'private-feishu-id', 'name': 'private-feishu-name', 'type': 'feishu'}
        private = self.record('private-title', 'dingtalk://message/private-url', visibility='public',
                              body_text='private-body', summary='private-summary', deadline='2099-01-02')
        self.storage.record_source(dingtalk, [private])
        self.storage.record_source(feishu, [self.record('private-type', 'https://example.org/private-type')])
        self.assertIs(self.storage.known_urls()[private['url']], True)
        public = self.record('公开通知', 'https://www.swu.edu.cn/info/1/8.htm',
                             published_at=(now().date() - timedelta(days=1)).isoformat())
        self.storage.record_source(SOURCE, [public, private, self.record('private-scheme', 'Feishu://message/private')])
        with self.storage.connect(write=True) as db:
            row = db.execute('SELECT visibility FROM notices WHERE source_id = ?', (dingtalk['id'],)).fetchone()
            self.assertEqual(row['visibility'], 'private_only')
            # Even inconsistent legacy data must stay private by source type.
            db.execute("UPDATE notices SET visibility = 'public' WHERE source_id = ?", (dingtalk['id'],))
            db.execute("UPDATE notices SET visibility = 'public' WHERE title IN ('private-type','private-scheme')")
            rows, _ = self.storage.public_snapshot(db, limit=1)
        self.assertEqual([row['title'] for row in rows], ['公开通知'])
        export(self.storage, [SOURCE, dingtalk, feishu], self.output)
        self.assertEqual(len(json.loads((self.output / 'sources.json').read_bytes())), 1)
        self.assertEqual(len(json.loads((self.output / 'notices.json').read_bytes())), 1)
        for filename in ('notices.json', 'sources.json', 'rss.xml', 'ddl.ics'):
            self.assertNotIn(b'private-', (self.output / filename).read_bytes())

    def test_migrates_existing_campus_boolean_and_source_state(self):
        legacy_dir = self.output.parent / 'legacy'
        legacy_dir.mkdir()
        legacy_db = legacy_dir / 'swu_notice.db'
        previous_schema = SCHEMA.replace(VISIBILITY_COLUMN, 'campus_only INTEGER NOT NULL').replace(
            ',\n    last_cursor_ts TEXT', ''
        )
        with closing(sqlite3.connect(legacy_db)) as db, db:
            db.executescript(previous_schema)
            db.executemany("""INSERT INTO notices (id,source_id,source_name,source_type,title,url,published_at,
                fetched_at,campus_only,detail_pending,is_notice,relevance_score,title_fingerprint,notified_mode)
                VALUES (?, 'old-source', '旧来源', ?, ?, ?, ?, ?, ?, 0, 1, 80, 'test', 'baseline')""",
                [(str(index), source_type, title, f'https://www.swu.edu.cn/info/1/{index}.htm',
                  now().date().isoformat(), now().isoformat(), campus)
                 for index, (source_type, title, campus) in enumerate([('school', '公开', 0),
                     ('college', '校内', 1), ('dingtalk', '消息', 0)])])
            db.execute("INSERT INTO source_state (source_id, initialized) VALUES ('old-source', 1)")
        migrated = Storage(legacy_dir)
        self.assertIsNone(migrated.last_cursor('old-source'))
        with migrated.connect() as db:
            self.assertEqual({row['title']: row['visibility'] for row in db.execute('SELECT * FROM notices')},
                             {'公开': 'public', '校内': 'campus_only', '消息': 'private_only'})
            self.assertEqual(db.execute("SELECT initialized FROM source_state").fetchone()[0], 1)
        self.assertIsNone(Storage(legacy_dir).last_cursor('old-source'))

    def test_cursor_and_baseline_coexist_with_stream_and_failed_polls(self):
        dingtalk = {'id': 'dws', 'name': '钉钉', 'type': 'dingtalk'}
        live = self.record('实时', 'dingtalk://message/live')
        old = self.record('历史', 'dingtalk://message/old')
        next_poll = self.record('后续', 'dingtalk://message/next')
        first_cursor = '2026-12-08 10:00:00'
        later_cursor = '2026-12-08 11:00:00'
        self.storage.record_source(dingtalk, [live], stream=True)
        self.assertIsNone(self.storage.last_cursor('dws'))
        self.storage.record_source(dingtalk, [live, old], cursor=first_cursor)
        self.storage.record_source(dingtalk, [], 'partial', cursor=later_cursor)
        self.assertEqual(self.storage.last_cursor('dws'), first_cursor)
        with self.assertRaises(KeyError):
            self.storage.record_source(dingtalk, [next_poll, {}], cursor=later_cursor)
        self.assertEqual(self.storage.last_cursor('dws'), first_cursor)
        self.storage.record_source(dingtalk, [next_poll], cursor=later_cursor)
        self.storage.record_source(dingtalk, [], cursor=first_cursor)
        self.assertEqual(self.storage.last_cursor('dws'), later_cursor)
        with self.storage.connect() as db:
            self.assertEqual({row['title']: row['notified_mode'] for row in db.execute('SELECT * FROM notices')},
                             {'实时': 'none', '历史': 'baseline', '后续': 'none'})

    def test_public_snapshot_sorts_dateless_after_dated_and_repairs_metadata_noise_title(self):
        today = now().date()
        dated = self.record('较早有日期通知', 'https://www.swu.edu.cn/info/1/10.htm',
                            published_at=(today - timedelta(days=5)).isoformat())
        dateless = self.record('无日期通知', 'https://www.swu.edu.cn/info/1/11.htm', published_at=None)
        noise = self.record('28', 'https://www.swu.edu.cn/info/1/12.htm',
                            published_at=today.isoformat())
        self.storage.record_source(SOURCE, [dateless, dated, noise])
        with self.storage.connect() as db:
            rows, _ = self.storage.public_snapshot(db)
        self.assertEqual([row['title'] for row in rows], ['28', '较早有日期通知', '无日期通知'])

        self.storage.record_source(SOURCE, [{
            'url': 'https://www.swu.edu.cn/info/1/12.htm',
            'title': '修复后的真实通知标题',
            'metadata_only': True,
        }])
        with self.storage.connect() as db:
            rows, _ = self.storage.public_snapshot(db)
        self.assertEqual([row['title'] for row in rows], ['修复后的真实通知标题', '较早有日期通知', '无日期通知'])

    def test_migrates_summary_source_and_wechat_college_and_ai_backfill(self):
        legacy_dir = self.output.parent / 'legacy_summary'
        legacy_dir.mkdir()
        legacy_db = legacy_dir / 'swu_notice.db'
        legacy_schema = SCHEMA.replace("\n    summary_source TEXT NOT NULL DEFAULT '',", '')
        with closing(sqlite3.connect(legacy_db)) as db, db:
            db.executescript(legacy_schema)
            today_iso = now().date().isoformat()
            db.executemany("""INSERT INTO notices (id,source_id,source_name,source_type,title,url,published_at,
                fetched_at,visibility,detail_pending,is_notice,relevance_score,summary,ai_reason,title_fingerprint,notified_mode)
                VALUES (?, 's', '来源', 'school', ?, ?, ?, ?, 'public', 0, 1, 80, ?, ?, 'fp', 'baseline')""",
                [('r1', '规则摘要通知', 'https://www.swu.edu.cn/info/1/20.htm', today_iso, now().isoformat(), '规则', '关键词规则'),
                 ('r2', 'AI摘要通知', 'https://www.swu.edu.cn/info/1/21.htm', today_iso, now().isoformat(), '精炼', '全校'),
                 ('r3', '空摘要通知', 'https://www.swu.edu.cn/info/1/22.htm', today_iso, now().isoformat(), '', '关键词规则')])
        migrated = Storage(legacy_dir)
        with migrated.connect() as db:
            sources_map = {row['id']: row['summary_source'] for row in db.execute('SELECT id, summary_source FROM notices')}
        self.assertEqual(sources_map, {'r1': 'rule', 'r2': 'ai', 'r3': ''})

        wechat_source = {'id': 'wechat-all', 'name': '微信公众号', 'type': 'wechat', 'url': 'http://127.0.0.1:8001/feed/all.json'}
        today_iso = now().date().isoformat()
        self.storage.record_source(wechat_source, [
            self.record('计信奖学金通知', 'https://mp.weixin.qq.com/s/1', published_at=today_iso,
                        account_name='计信学院官微', college='计算机与信息科学学院 / 软件学院',
                        body_text='请全院本科生于本周五前报名。', summary='旧规则摘要', summary_source='rule'),
            self.record('校内通知不回填', 'https://www.swu.edu.cn/info/1/30.htm', published_at=today_iso,
                        campus_only=True, body_text='校内正文内容。', summary='校内规则摘要', summary_source='rule'),
        ])
        pending = self.storage.pending_ai_summaries(limit=10, days=30)
        self.assertEqual(1, len(pending))
        self.assertEqual('计信学院官微', pending[0]['source_name'])
        self.assertEqual('计算机与信息科学学院 / 软件学院', pending[0]['college'])

        # Strict public guard on update_ai_analysis
        with self.storage.connect() as db:
            campus_id = db.execute("SELECT id FROM notices WHERE visibility = 'campus_only'").fetchone()['id']
        self.storage.update_ai_analysis(campus_id, {
            **analysis(True, 90, summary='不应写入', summary_source='ai', ai_reason='AI'),
        })
        with self.storage.connect() as db:
            self.assertEqual(db.execute('SELECT summary_source FROM notices WHERE id = ?', (campus_id,)).fetchone()[0], 'rule')

        env = {'DATA_DIR': str(self.output.parent / 'private'), 'PUBLIC_DIR': str(self.output), 'OPENAI_API_KEY': ''}
        with patch.dict(os.environ, env):
            with self.assertLogs(level='ERROR'):
                self.assertEqual(1, main(['backfill-summaries']))

        client = Mock()
        ai_payload = {'is_notice': True, 'relevance_score': 88, 'audience': '计信学院本科生',
                      'category': '奖助评优', 'notice_kind': 'upcoming', 'deadline': None,
                      'summary': '计信学院本科生须于本周五前完成奖学金线上报名提交材料。', 'reason': '本院奖助'}
        client.chat.completions.create.side_effect = [
            APITimeoutError(request=httpx.Request('POST', 'https://example.org')),
            Mock(choices=[Mock(message=Mock(content=json.dumps(ai_payload)))]),
        ]
        with patch.dict(os.environ, env):
            from swu_notice.analyzer import Analyzer
            settings = Settings()
            failing_analyzer = Analyzer({}, client)
            with self.assertLogs(level='WARNING'):
                self.assertEqual(0, backfill_summaries(settings, self.storage, {}, analyzer=failing_analyzer))
            self.assertEqual(1, len(self.storage.pending_ai_summaries()))

            good_analyzer = Analyzer({}, client)
            self.assertEqual(1, backfill_summaries(settings, self.storage, {}, analyzer=good_analyzer))
            self.assertEqual([], self.storage.pending_ai_summaries())

        self.storage.record_source(wechat_source, [
            self.record('另一条待补全通知', 'https://mp.weixin.qq.com/s/2', published_at=today_iso,
                        account_name='青春西大', body_text='全校本科生可报名参加志愿活动。',
                        summary='规则摘要', summary_source='rule'),
        ])
        client2 = Mock()
        client2.chat.completions.create.return_value.choices = [
            Mock(message=Mock(content=json.dumps({**ai_payload, 'summary': '全校本科生可报名参加本期志愿服务活动，请及时提交申请。'})))
        ]
        with patch.dict(os.environ, {**env, 'OPENAI_API_KEY': 'test-key', 'AI_BACKFILL_BATCH': '5'}), \
             patch('swu_notice.cli.Analyzer', return_value=Analyzer({}, client2)):
            settings = Settings()
            fetcher = Mock()
            fetcher.fetch_all.return_value = [FetchResult(wechat_source, [])]
            with patch('swu_notice.cli.active_sources', return_value=[wechat_source]):
                collect(settings, self.storage, fetcher, Mock(), {}, no_mail=True)
        notices = {row['title']: row for row in json.loads((self.output / 'notices.json').read_bytes())}
        self.assertTrue(notices['计信奖学金通知']['ai_summary'])
        self.assertTrue(notices['另一条待补全通知']['ai_summary'])
        self.assertNotIn('ai_summary', notices['校内通知不回填'])

        stdout = io.StringIO()
        with patch.dict(os.environ, {**env, 'OPENAI_API_KEY': 'test-key'}), redirect_stdout(stdout):
            self.assertEqual(0, main(['backfill-summaries', '--limit', '5', '--days', '30']))
        self.assertEqual({'updated': 0}, json.loads(stdout.getvalue()))

    def test_migrates_notice_kind_and_reclassify_cli(self):
        legacy_dir = self.output.parent / 'legacy_notice_kind'
        legacy_dir.mkdir()
        legacy_db = legacy_dir / 'swu_notice.db'
        legacy_schema = SCHEMA.replace("\n    notice_kind TEXT NOT NULL DEFAULT 'upcoming',", '')
        today_iso = now().date().isoformat()
        with closing(sqlite3.connect(legacy_db)) as db, db:
            db.executescript(legacy_schema)
            db.execute("""INSERT INTO notices (id,source_id,source_name,source_type,title,url,published_at,
                fetched_at,visibility,detail_pending,body_text,is_notice,relevance_score,category,summary,
                summary_source,ai_reason,title_fingerprint,notified_mode)
                VALUES ('m1','swu-main','西南大学','school','校级老数据','https://www.swu.edu.cn/info/1/40.htm',
                ?,?,'public',0,'老正文',1,80,'其他','老摘要','rule','关键词规则','fp','baseline')""",
                       (today_iso, now().isoformat()))
        migrated = Storage(legacy_dir)
        with migrated.connect() as db:
            cols = {row['name'] for row in db.execute('PRAGMA table_info(notices)')}
            self.assertIn('notice_kind', cols)
            self.assertEqual(db.execute("SELECT notice_kind FROM notices WHERE id='m1'").fetchone()[0], 'upcoming')

        self.storage.record_source(SOURCE, [
            {**analysis(True, 35, '竞赛科研'), 'title': '中共西南大学创新创业学院委员会理论学习中心组学习会议简报',
             'url': 'https://www.swu.edu.cn/info/1/50.htm', 'published_at': today_iso,
             'body_text': '各学院：会议围绕科研育人展开专题学习。', 'summary': '旧摘要', 'summary_source': 'rule'},
            {**analysis(True, 55, '其他'), 'title': '关于2026年本科生国家奖学金推荐人选公示',
             'url': 'https://www.swu.edu.cn/info/1/51.htm', 'published_at': today_iso,
             'body_text': '全校本科生：公示名单见附件。', 'summary': '旧摘要', 'summary_source': 'rule'},
            {**analysis(True, 10, '招标采购'), 'title': '实验器材采购公告',
             'url': 'https://www.swu.edu.cn/info/1/52.htm', 'published_at': today_iso,
             'body_text': '全校采购招标公告。', 'summary': '', 'summary_source': ''},
            {**analysis(True, 90, '奖助评优'), 'title': 'AI保留通知',
             'url': 'https://www.swu.edu.cn/info/1/53.htm', 'published_at': today_iso,
             'body_text': '正文内容', 'summary': '保留的AI精炼摘要', 'summary_source': 'ai'},
            {**analysis(True, 85, '教务考试'), 'title': '历史AI旧分类选课通知',
             'url': 'https://www.swu.edu.cn/info/1/54.htm', 'published_at': today_iso,
             'body_text': '全校本科生按时选课。', 'summary': '历史AI摘要必须保留', 'summary_source': 'ai'},
            {**analysis(True, 60, '其他'), 'title': '校内数据不得重分类',
             'url': 'https://www.swu.edu.cn/info/1/55.htm', 'published_at': today_iso,
             'campus_only': True, 'body_text': '校内正文', 'summary': '校内规则摘要', 'summary_source': 'rule'},
            {**analysis(True, 75, '其他'), 'title': '私有消息不得重分类',
             'url': 'https://www.swu.edu.cn/info/1/57.htm', 'published_at': today_iso,
             'visibility': 'private_only', 'body_text': '奖学金私信', 'summary': '私信摘要', 'summary_source': 'rule'},
            {**analysis(False, 0, '其他'), 'title': '非通知',
             'url': 'https://www.swu.edu.cn/info/1/56.htm', 'published_at': today_iso,
             'body_text': '略', 'summary': '', 'summary_source': ''},
        ])

        direct_count, direct_cats, direct_kinds = self.storage.reclassify_public_rows(
            lambda rec, src: {**analysis(True, 80, '学术科研', notice_kind='report'), 'summary': rec['body_text'], 'summary_source': 'rule'}
        )
        self.assertEqual(direct_count, 3)
        self.assertEqual(direct_cats, {'学术科研': 3})
        self.assertEqual(direct_kinds, {'report': 3})
        with self.storage.connect() as db:
            self.assertEqual(db.execute("SELECT category FROM notices WHERE title='历史AI旧分类选课通知'").fetchone()[0], '教务考试')
            self.assertEqual(db.execute("SELECT category FROM notices WHERE title='私有消息不得重分类'").fetchone()[0], '其他')

        env = {'DATA_DIR': str(self.output.parent / 'private'), 'PUBLIC_DIR': str(self.output), 'OPENAI_API_KEY': 'unused-key'}
        stdout = io.StringIO()
        with patch.dict(os.environ, env), patch('swu_notice.analyzer.OpenAI') as openai_cls, redirect_stdout(stdout):
            self.assertEqual(0, main(['reclassify']))
        openai_cls.assert_not_called()
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload['updated'], 4)
        self.assertEqual(payload['categories'], {'党建思政': 1, '奖助评优': 1, '行政人事': 1, '教务培养': 1})
        self.assertEqual(payload['kinds'], {'report': 1, 'publicity': 1, 'upcoming': 2})

        notices = {row['title']: row for row in json.loads((self.output / 'notices.json').read_bytes())}
        party = notices['中共西南大学创新创业学院委员会理论学习中心组学习会议简报']
        self.assertEqual((party['category'], party['notice_kind']), ('党建思政', 'report'))
        self.assertEqual(party['summary'], '会议围绕科研育人展开专题学习。')
        award = notices['关于2026年本科生国家奖学金推荐人选公示']
        self.assertEqual((award['category'], award['notice_kind']), ('奖助评优', 'publicity'))
        self.assertEqual(award['audience'], '全校本科生')
        self.assertEqual(notices['实验器材采购公告']['category'], '行政人事')
        self.assertEqual(notices['AI保留通知']['summary'], '保留的AI精炼摘要')
        self.assertTrue(notices['AI保留通知']['ai_summary'])
        self.assertEqual(notices['历史AI旧分类选课通知']['category'], '教务培养')
        self.assertEqual(notices['历史AI旧分类选课通知']['summary'], '历史AI摘要必须保留')
        self.assertNotIn('category', notices['校内数据不得重分类'])
        self.assertNotIn('私有消息不得重分类', notices)
        with self.storage.connect() as db:
            proc_score = db.execute("SELECT relevance_score FROM notices WHERE title='实验器材采购公告'").fetchone()[0]
            campus_cat = db.execute("SELECT category FROM notices WHERE title='校内数据不得重分类'").fetchone()[0]
            private_cat = db.execute("SELECT category FROM notices WHERE title='私有消息不得重分类'").fetchone()[0]
        self.assertEqual(proc_score, 10)
        self.assertEqual(campus_cat, '其他')
        self.assertEqual(private_cat, '其他')

    def test_reclassify_uses_same_profile_as_normal_collection(self):
        source = {**SOURCE, 'id': 'cis-gztz', 'type': 'college', 'college': '计算机与信息科学学院'}
        title = '关于安排硕士研究生论文答辩的通知'
        self.storage.record_source(source, [self.record(title, 'https://cis.swu.edu.cn/info/1/1.htm')])
        env = {'DATA_DIR': str(self.output.parent / 'private'), 'PUBLIC_DIR': str(self.output)}
        with patch.dict(os.environ, env):
            reclassify_public_notices(Settings(), self.storage, {'身份': '西南大学本科生'})
        with self.storage.connect() as db:
            self.assertEqual(db.execute('SELECT relevance_score FROM notices WHERE title = ?', (title,)).fetchone()[0], 45)

    def test_pending_ai_summaries_prioritizes_upcoming_deadlines_over_reports(self):
        today = now().date()
        self.storage.record_source(SOURCE, [
            self.record('今日往期报道', 'https://www.swu.edu.cn/info/1/60.htm',
                        published_at=today.isoformat(), notice_kind='report',
                        body_text='报道正文内容。', summary='规则摘要', summary_source='rule'),
            self.record('今日普通预告', 'https://www.swu.edu.cn/info/1/61.htm',
                        published_at=today.isoformat(), notice_kind='upcoming',
                        body_text='普通预告正文内容。', summary='规则摘要', summary_source='rule'),
            self.record('早先发布近3天截止', 'https://www.swu.edu.cn/info/1/62.htm',
                        published_at=(today - timedelta(days=45)).isoformat(),
                        notice_kind='upcoming', deadline=(today + timedelta(days=3)).isoformat(),
                        body_text='早先发布但临近截止。', summary='规则摘要', summary_source='rule'),
            self.record('近10天截止公示', 'https://www.swu.edu.cn/info/1/63.htm',
                        published_at=(today - timedelta(days=10)).isoformat(),
                        notice_kind='publicity', deadline=(today + timedelta(days=10)).isoformat(),
                        body_text='近10天截止公示正文。', summary='规则摘要', summary_source='rule'),
            self.record('近25天截止预告', 'https://www.swu.edu.cn/info/1/64.htm',
                        published_at=today.isoformat(),
                        notice_kind='upcoming', deadline=(today + timedelta(days=25)).isoformat(),
                        body_text='近25天截止预告正文。', summary='规则摘要', summary_source='rule'),
            self.record('校内限权不得进入队列', 'https://www.swu.edu.cn/info/1/65.htm',
                        published_at=today.isoformat(), campus_only=True,
                        notice_kind='upcoming', deadline=(today + timedelta(days=2)).isoformat(),
                        body_text='校内通知正文。', summary='校内摘要', summary_source='rule'),
        ])
        pending_titles = [row['title'] for row in self.storage.pending_ai_summaries(limit=10, days=30)]
        self.assertEqual([
            '早先发布近3天截止',
            '近10天截止公示',
            '近25天截止预告',
            '今日普通预告',
            '今日往期报道',
        ], pending_titles)

    def test_upsert_title_upgrade_metadata_backfill_and_procurement_pending_exclusion(self):
        today = now().date().isoformat()
        pending_url = 'https://www.swu.edu.cn/info/1/70.htm'
        self.storage.record_source(SOURCE, [
            self.record('关于开展2026年...', pending_url, detail_pending=True, published_at=None),
            self.record('实验室设备招标采购公告', 'https://www.swu.edu.cn/info/1/71.htm',
                        published_at=today, body_text='采购正文内容。',
                        relevance_score=10, category='行政人事', summary='', summary_source='', ai_reason='招采预筛'),
            self.record('校内截断标题...', 'https://www.swu.edu.cn/info/1/72.htm',
                        published_at=today, campus_only=True, body_text='校内正文'),
        ])
        self.assertEqual([], self.storage.pending_ai_summaries(limit=10, days=30))
        corrupted_titles = {row['title'] for row in self.storage.corrupted_title_rows()}
        self.assertEqual({'关于开展2026年...', '校内截断标题...'}, corrupted_titles)

        # UPSERT_NOTICE updates title and title_fingerprint when detail_pending resolves
        self.storage.record_source(SOURCE, [
            self.record('关于开展2026年本科生创新项目申报的通知', pending_url,
                        detail_pending=False, published_at=None, body_text='正文'),
        ])
        # metadata_only ('is_notice' not in record) upgrades strict prefix/truncated title and backfills published_at
        self.storage.record_source(SOURCE, [
            {'url': pending_url, 'title': '关于开展2026年本科生创新项目申报的通知（修订）',
             'published_at': today, 'metadata_only': True},
            {'url': 'https://www.swu.edu.cn/info/1/72.htm',
             'title': '校内截断标题完整版通知', 'metadata_only': True},
        ])
        with self.storage.connect() as db:
            row70 = db.execute('SELECT title, title_fingerprint, published_at FROM notices WHERE url = ?', (pending_url,)).fetchone()
            row72 = db.execute("SELECT title FROM notices WHERE url = 'https://www.swu.edu.cn/info/1/72.htm'").fetchone()
        self.assertEqual('关于开展2026年本科生创新项目申报的通知（修订）', row70['title'])
        self.assertEqual(today, row70['published_at'])
        self.assertIn('修订', row70['title_fingerprint'])
        self.assertEqual('校内截断标题完整版通知', row72['title'])

    def test_refresh_repairs_future_dates_only(self):
        url = 'https://www.swu.edu.cn/info/1/79.htm'
        self.storage.record_source(SOURCE, [self.record('公示', url, published_at='2999-03-01')])
        with self.storage.connect(write=True) as db:
            db.execute("UPDATE notices SET fetched_at = '2026-01-01T15:06:00+08:00'")
        for candidate, expected in [('2999-02-01', '2999-03-01'), ('2026-01-02', '2026-01-02'),
                                    ('2025-12-31', '2026-01-02')]:
            self.storage.record_source(SOURCE, [dict(url=url, published_at=candidate, metadata_only=True)])
            with self.storage.connect() as db:
                self.assertEqual(expected, db.execute("SELECT published_at FROM notices").fetchone()[0])

    def test_reclassify_clears_legacy_ai_report_dates(self):
        today = now().date().isoformat()
        self.storage.record_source(SOURCE, [
            {**analysis(True, 50, '旧分类'),
             'title': '文学院2026年迎新晚会圆满举办',
             'url': 'https://www.swu.edu.cn/info/1/80.htm',
             'published_at': today,
             'deadline': today,
             'event_date': today,
             'body_text': '晚会顺利举办。',
             'summary': '保留历史AI摘要。',
             'summary_source': 'ai'},
        ])
        with patch.dict(os.environ, {'DATA_DIR': str(self.output.parent / 'private'), 'PUBLIC_DIR': str(self.output)}):
            reclassify_public_notices(Settings(), self.storage)
        with self.storage.connect() as db:
            row = db.execute("SELECT notice_kind, deadline, event_date, summary FROM notices WHERE url = 'https://www.swu.edu.cn/info/1/80.htm'").fetchone()
        self.assertEqual('report', row['notice_kind'])
        self.assertIsNone(row['deadline'])
        self.assertIsNone(row['event_date'])
        self.assertEqual('保留历史AI摘要。', row['summary'])

    def test_export_jsp_fallback_rss_escaping_calendar_guards_and_write_lock(self):
        today = now().date().isoformat()
        self.assertEqual(
            'https://sub.swu.edu.cn/custom_content.jsp?urltype=news.NewsContentUrl&wbtreeid=100&wbnewsid=1234567890123456&wbcontentid=9',
            restricted_link('https://sub.swu.edu.cn/custom_content.jsp?urltype=news.NewsContentUrl&wbtreeid=100&wbnewsid=1234567890123456&wbcontentid=9&token=secret#frag'),
        )
        # Stored public_url with stripped .jsp query params recomputes from raw url
        recomputed_row = {
            'id': 'id1', 'title': '校内JSP通知', 'published_at': today,
            'source_id': SOURCE['id'], 'source_name': SOURCE['name'], 'source_type': 'school', 'college': None,
            'url': 'https://sub.swu.edu.cn/nr.jsp?urltype=news.NewsContentUrl&wbtreeid=12&wbnewsid=345678901234&token=secret',
            'public_url': 'https://sub.swu.edu.cn/nr.jsp',
            'visibility': 'campus_only', 'detail_pending': 0,
            'category': '其他', 'audience': '', 'deadline': None, 'summary': 'secret', 'summary_source': 'rule', 'notice_kind': 'upcoming',
        }
        pub = public_notice(recomputed_row)
        self.assertEqual(
            'https://sub.swu.edu.cn/nr.jsp?urltype=news.NewsContentUrl&wbtreeid=12&wbnewsid=345678901234',
            pub['url'],
        )
        self.assertNotIn('summary', pub)

        # After XML decoding, the description must still be safe to render as HTML.
        rss_bytes = rss([{
            'id': 'r1', 'title': 'A & B', 'url': 'https://www.swu.edu.cn/info/1/1.htm',
            'published_at': today, 'campus_only': False, 'summary': 'A & B <b>测试</b>',
        }])
        self.assertEqual(
            'A &amp; B &lt;b&gt;测试&lt;/b&gt;',
            ET.fromstring(rss_bytes).findtext('./channel/item/description'),
        )

        # calendar skips notice_kind == 'report' and invalid ISO deadlines cleanly
        ics_bytes = calendar([
            {'id': 'c1', 'title': '往期报道有假期限', 'url': 'https://www.swu.edu.cn/info/1/1.htm',
             'campus_only': False, 'notice_kind': 'report', 'deadline': '2099-05-01'},
            {'id': 'c2', 'title': '坏日期不崩溃', 'url': 'https://www.swu.edu.cn/info/1/2.htm',
             'campus_only': False, 'notice_kind': 'upcoming', 'deadline': 'not-a-date-string'},
            {'id': 'c3', 'title': '有效预告', 'url': 'https://www.swu.edu.cn/info/1/3.htm',
             'campus_only': False, 'notice_kind': 'upcoming', 'deadline': '2099-06-01'},
        ])
        self.assertEqual(1, ics_bytes.count(b'BEGIN:VEVENT\r\n'))
        self.assertIn('有效预告'.encode(), ics_bytes)

        # Publication stays inside the same lock as the snapshot read.
        connect_calls = []
        write_events = []
        orig_connect = self.storage.connect
        in_db = [False]

        from contextlib import contextmanager

        @contextmanager
        def tracked_connect(write=False):
            connect_calls.append(write)
            in_db[0] = True
            try:
                with orig_connect(write=write) as db:
                    yield db
            finally:
                in_db[0] = False

        def tracked_atomic_write(path, payload):
            write_events.append((path.name, in_db[0]))

        with patch.object(self.storage, 'connect', side_effect=tracked_connect), \
             patch('swu_notice.exporter.atomic_write', side_effect=tracked_atomic_write):
            export(self.storage, [SOURCE], self.output)
        self.assertEqual([True], connect_calls)
        self.assertEqual(9, len(write_events))
        self.assertEqual(('metadata.json', True), write_events[-1])
        self.assertIn(('competitions.json', True), write_events)
        self.assertIn(('competitions.ics', True), write_events)
        self.assertTrue(all(inside for _, inside in write_events))

    def test_reclassify_idempotently_refreshes_ylpsy_audience_profile_without_touching_ai_summary(self):
        ylpsy = {
            'id': 'college-ylpsy',
            'name': '袁隆平书院（创新创业学院）',
            'type': 'college',
            'college': '袁隆平书院',
            'url': 'https://ylpsy.swu.edu.cn/',
        }
        today_iso = now().date().isoformat()
        old_profile = {'scope': 'college', 'roles': ['undergrad'], 'grades': [], 'campuses': []}
        self.storage.record_source(ylpsy, [
            {
                **analysis(True, 45, '学术科研'),
                'title': '关于开展2026年中国国际大学生创新大赛西南大学校赛的通知',
                'url': 'https://ylpsy.swu.edu.cn/info/1/10.htm',
                'published_at': today_iso,
                'body_text': '请各学院组织本科生积极申报参赛。',
                'audience_profile': old_profile,
                'summary': '保留历史AI精炼摘要不可覆盖',
                'summary_source': 'ai',
            },
            {
                **analysis(True, 45, '行政人事'),
                'title': '袁隆平书院关于班主任选聘的通知',
                'url': 'https://ylpsy.swu.edu.cn/info/1/11.htm',
                'published_at': today_iso,
                'body_text': '请按院内通知要求办理。',
                'audience_profile': {'scope': 'college', 'roles': [], 'grades': [], 'campuses': []},
                'summary': '保留院内AI摘要',
                'summary_source': 'ai',
            },
        ])
        env = {'DATA_DIR': str(self.output.parent / 'private'), 'PUBLIC_DIR': str(self.output)}
        with patch.dict(os.environ, env):
            first = reclassify_public_notices(Settings(), self.storage, {'身份': '西南大学本科生'})
            second = reclassify_public_notices(Settings(), self.storage, {'身份': '西南大学本科生'})
        self.assertEqual(1, first['audience_refreshed'])
        self.assertEqual(0, second['audience_refreshed'])
        with self.storage.connect() as db:
            row = db.execute("SELECT summary, summary_source, audience_profile, notified_mode FROM notices WHERE url LIKE '%/10.htm'").fetchone()
            internal = db.execute("SELECT audience_profile FROM notices WHERE url LIKE '%/11.htm'").fetchone()
        self.assertEqual('保留历史AI精炼摘要不可覆盖', row['summary'])
        self.assertEqual('ai', row['summary_source'])
        self.assertEqual('baseline', row['notified_mode'])
        self.assertEqual('school', json.loads(row['audience_profile'])['scope'])
        self.assertEqual('college', json.loads(internal['audience_profile'])['scope'])


if __name__ == '__main__':
    unittest.main()
