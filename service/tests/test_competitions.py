import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from swu_notice.analyzer import analysis
from swu_notice.cli import main, sync_competitions
from swu_notice.competition_fetcher import (
    CompetitionFetchError,
    CompetitionFetcher,
    parse_schedule_dates,
    validate_external_https_url,
)
from swu_notice.competitions import (
    TAG_IDS,
    TRACK_IDS,
    build_competitions_payload,
    competitions_calendar,
    historical_onset_info,
    historical_season_blocks,
    load_catalog,
    match_notice_to_competitions,
    safe_https_url,
    validate_catalog,
)
from swu_notice.config import SHANGHAI, Settings, now
from swu_notice.exporter import export
from swu_notice.mailer import Mailer
from swu_notice.storage import Storage

PUBLIC_DNS = lambda host, port, type=0: [(2, 1, 6, "", ("93.184.216.34", port))]
PRIVATE_DNS = lambda host, port, type=0: [(2, 1, 6, "", ("10.0.0.5", port))]

SOURCE = {
    "id": "swu-main",
    "name": "西南大学",
    "type": "school",
    "url": "https://www.swu.edu.cn/tzgg.htm",
}
YLPSY = {
    "id": "college-ylpsy",
    "name": "袁隆平书院（创新创业学院）",
    "type": "college",
    "college": "袁隆平书院",
    "url": "https://ylpsy.swu.edu.cn/",
    "school_scope_title_pattern": "西南大学|全校|创新创业|大创|中国国际大学生创新大赛|挑战杯|竞赛|众创空间",
}


class CompetitionsCatalogAndAssemblerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.storage = Storage(self.root / "private")
        self.output = self.root / "public"
        self.catalog = load_catalog()

    def _rec(self, idx, title, **extra):
        return {
            **analysis(True, 75, "学术科研"),
            "title": title,
            "url": f"https://www.swu.edu.cn/info/1/{idx}.htm",
            "published_at": now().date().isoformat(),
            **extra,
        }

    def test_catalog_schema_mandatory_competitions_and_https_urls(self):
        self.assertGreaterEqual(len(self.catalog), 58)
        ids = {item["id"] for item in self.catalog}
        self.assertEqual(len(ids), len(self.catalog))
        self.assertEqual({item["track"] for item in self.catalog}, set(TRACK_IDS))
        used_tags = {tag for item in self.catalog for tag in item["tags"]}
        self.assertEqual(used_tags, set(TAG_IDS))

        mandatory_ids = {
            # CIS/SE "五育" 16 + 大创
            "cniic", "challenge-cup-academic", "icpc", "cumcm", "nuedc", "mcm-icm",
            "ccpc", "robomaster-robocon", "jsjds", "c4-bigdata", "c4-gplt", "c4-mobile",
            "c4-net", "c4-ai", "c4-wechat", "robocup-china", "ciscn", "cnsoftbei",
            "caai-crai", "socchina", "nscscc", "dachuang",
            # CERACU-28 remaining + 码蹄杯
            "lanqiao", "ccf-ccsp", "astar-baidu", "matiji", "huawei-ict", "tipdm-teddy",
            "fwwb", "wutong-bigdata", "ncccu", "sw-innovation", "mooctest", "iot-china",
            "iscc", "nccc", "aic-global", "tianchi-aliyun", "pan-pearl-cs", "h3c-cup",
            # SWU flagship & cross-disciplinary CAHE-84
            "challenge-cup-business", "swu-hanhong-cup", "3chuang", "china-us-maker",
            "cmc-math", "cra-market-survey", "fltrp-etic", "sun-ada", "jienengjianpai",
            "smartcar", "univ-ic", "opt-design", "datang-cup", "robot-creative", "raicom",
            "culsc", "cupet", "chemlab", "umic", "structural-design", "zhoupeiyuan",
            "chemdesign", "cubec", "xuechuang-cup", "ncda", "milan-design-week",
            "cpipc-grad", "tianjiabing-teaching",
        }
        self.assertTrue(mandatory_ids.issubset(ids), f"Missing: {mandatory_ids - ids}")

        for item in self.catalog:
            self.assertIsNotNone(safe_https_url(item["official_url"]), item["id"])
            for url in item["notice_urls"]:
                self.assertIsNotNone(safe_https_url(url), f"{item['id']} -> {url}")

        base = {
            "id": "demo-contest", "name": "示例竞赛", "short_name": "示例",
            "track": "algorithm", "organizer": "组委会", "official_url": "https://example.org/contest",
            "tags": ["cahe-84"], "audiences": ["undergrad"], "typical_months": [4],
            "summary": "说明", "match_patterns": {"include": ["示例竞赛"], "exclude": []},
        }
        self.assertEqual(1, len(validate_catalog({"competitions": [base]})))
        for bad in (
            {**base, "id": "Bad_ID"},
            {**base, "track": "unknown"},
            {**base, "tags": ["bad-tag"]},
            {**base, "official_url": "http://example.org"},
            {**base, "official_url": "https://user:pass@example.org"},
            {**base, "notice_urls": ["http://example.org/news"]},
            {**base, "typical_months": [13]},
            {**base, "match_patterns": {"include": []}},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_catalog({"competitions": [bad]})

    def test_catalog_match_patterns_positive_and_disambiguation(self):
        cases = [
            ("中国国际大学生创新大赛（2026）西南大学校赛报名通知", ["cniic"]),
            ("关于开展第十九届“挑战杯”全国大学生课外学术科技作品竞赛校赛的通知", ["challenge-cup-academic"]),
            ("关于开展第十五届“挑战杯”中国大学生创业计划竞赛校内选拔的通知", ["challenge-cup-business"]),
            ("西南大学2026年大学生数学建模竞赛校赛报名通知", ["cumcm"]),
            ("2026年美国大学生数学建模竞赛（MCM/ICM）校内培训与报名通知", ["mcm-icm"]),
            ("关于组织参加2026年中国研究生数学建模竞赛的通知", ["cpipc-grad"]),
            ("西南大学第十九届“含弘杯”学生课外学术科技作品竞赛通知", ["swu-hanhong-cup"]),
            ("关于2026年码蹄杯全国大学生程序设计大赛报名的通知", ["matiji"]),
            ("第十七届蓝桥杯全国软件和信息技术专业人才大赛报名通知", ["lanqiao"]),
            ("关于参加2026年全国大学生信息安全竞赛（CISCN）的通知", ["ciscn"]),
            ("2026年全国大学生信息安全与对抗技术竞赛（ISCC）校内组织通知", ["iscc"]),
            ("关于开展2026年“田家炳杯”全国师范生教学技能竞赛选拔的通知", ["tianjiabing-teaching"]),
            ("关于举办西南大学2026年青年教师教学创新大赛的通知", []),
        ]
        for title, expected in cases:
            with self.subTest(title=title):
                row = {
                    "id": "n1", "title": title, "body_text": "",
                    "visibility": "public", "detail_pending": 0, "notice_kind": "upcoming",
                }
                self.assertEqual(expected, match_notice_to_competitions(row, self.catalog))

    def test_privacy_boundary_campus_only_and_private_isolation(self):
        future_ddl = (now().date() + timedelta(days=12)).isoformat()
        dingtalk = {"id": "dws", "name": "钉钉", "type": "dingtalk"}
        feishu = {"id": "feishu", "name": "飞书", "type": "feishu"}
        self.storage.record_source(dingtalk, [
            self._rec(1, "蓝桥杯私信提醒", url="dingtalk://message/secret-1",
                      body_text="private-dingtalk-body", deadline=future_ddl),
        ])
        self.storage.record_source(feishu, [
            self._rec(2, "ACM-ICPC 内部群通知", url="feishu://message/secret-2",
                      body_text="private-feishu-body", deadline=future_ddl),
        ])
        self.storage.record_source(SOURCE, [
            self._rec(
                10, "关于2026年蓝桥杯大赛校内报名的通知",
                url="https://www.swu.edu.cn/content_tz.jsp?wbnewsid=99&token=secret-tok",
                campus_only=True, body_text="secret-campus-body", summary="secret-summary",
                deadline=future_ddl, event_date=future_ddl, notice_kind="upcoming",
            ),
            self._rec(
                11, "喜报 | 我院学子在蓝桥杯大赛中荣获一等奖",
                url="https://www.swu.edu.cn/content_tz.jsp?wbnewsid=100",
                campus_only=True, notice_kind="upcoming",
            ),
            self._rec(
                12, "校内重要工作通知",
                url="https://www.swu.edu.cn/content_tz.jsp?wbnewsid=101",
                campus_only=True, body_text="正文提及蓝桥杯与ACM-ICPC，但绝不可被索引匹配",
            ),
            self._rec(
                13, "关于2026年ACM-ICPC校内选拔的通知",
                detail_pending=True, body_text="secret-pending-body", summary="secret-pending-summary",
                deadline=future_ddl, notice_kind="upcoming",
            ),
            self._rec(
                14, "喜报 | 我校在2026年全国大学生数学建模竞赛中斩获佳绩",
                notice_kind="report", summary="赛后喜报",
            ),
            self._rec(
                15, "关于组织参加2026年全国大学生数学建模竞赛校赛的通知",
                notice_kind="upcoming", deadline=future_ddl, summary="本科生组队报名参加国赛数模校内选拔。",
            ),
        ])

        export(self.storage, [SOURCE, dingtalk, feishu], self.output, catalog=self.catalog)
        raw_json = (self.output / "competitions.json").read_text(encoding="utf-8")
        raw_ics = (self.output / "competitions.ics").read_text(encoding="utf-8")
        for forbidden in ("secret-", "private-", "dingtalk://", "feishu://", "蓝桥杯私信"):
            self.assertNotIn(forbidden, raw_json)
            self.assertNotIn(forbidden, raw_ics)

        payload = json.loads(raw_json)
        self.assertEqual(1, payload["schema_version"])
        by_id = {item["id"]: item for item in payload["competitions"]}

        # Confirmed public upcoming notice links and promotes status + confidence
        cumcm = by_id["cumcm"]
        self.assertEqual("open", cumcm["status"])
        self.assertEqual("swu_official", cumcm["confidence"])
        self.assertEqual(future_ddl, cumcm["swu_deadline"])
        self.assertEqual(future_ddl, cumcm["effective_deadline"])
        self.assertEqual(1, len(cumcm["swu_notices"]))
        self.assertFalse(cumcm["swu_notices"][0]["campus_only"])
        self.assertIn("UID:comp-cumcm-swu-ddl@swu-notice", raw_ics)

        # campus_only & detail_pending: index-only (7 keys), title-only report excluded, never open/swu_official
        lanqiao = by_id["lanqiao"]
        self.assertEqual(1, len(lanqiao["swu_notices"]))
        restricted_item = lanqiao["swu_notices"][0]
        self.assertEqual(
            set(restricted_item.keys()),
            {"id", "title", "published_at", "source_name", "college", "url", "campus_only"},
        )
        self.assertTrue(restricted_item["campus_only"])
        self.assertEqual("https://www.swu.edu.cn/content_tz.jsp?wbnewsid=99", restricted_item["url"])
        self.assertIsNone(lanqiao["swu_deadline"])
        self.assertNotEqual("open", lanqiao["status"])
        self.assertNotEqual("swu_official", lanqiao["confidence"])
        self.assertNotIn("comp-lanqiao-", raw_ics)

        icpc = by_id["icpc"]
        self.assertEqual(1, len(icpc["swu_notices"]))
        self.assertEqual(
            set(icpc["swu_notices"][0].keys()),
            {"id", "title", "published_at", "source_name", "college", "url", "campus_only"},
        )
        self.assertTrue(icpc["swu_notices"][0]["campus_only"])
        self.assertIsNone(icpc["swu_deadline"])
        self.assertNotEqual("open", icpc["status"])
        self.assertNotEqual("swu_official", icpc["confidence"])
        self.assertNotIn("comp-icpc-", raw_ics)

    def test_campus_extras_filters_faculty_lifestyle_and_120d_window(self):
        today = now().date()
        future_ddl = (today + timedelta(days=10)).isoformat()
        old_day = (today - timedelta(days=130)).isoformat()
        self.storage.record_source(SOURCE, [
            self._rec(20, "关于举办西南大学2026年“经管杯”商业案例分析大赛的通知",
                      deadline=future_ddl, summary="全校本科生可组队参赛。"),
            self._rec(21, "关于开展2026年化学专业实验技能竞赛的通知",
                      notice_kind="publicity", summary="复赛入围名单公示。"),
            self._rec(22, "关于举办2026年青年教师教学技能竞赛的通知", deadline=future_ddl),
            self._rec(23, "关于开展冬至包饺子大赛的通知", deadline=future_ddl),
            self._rec(24, "关于举办校园十佳歌手大赛的通知", deadline=future_ddl),
            self._rec(25, "关于开展2026年寝室风采大赛的通知", deadline=future_ddl),
            self._rec(26, "关于开展2026年大学生简历大赛的通知", deadline=future_ddl),
            self._rec(27, "关于举办130天前“物理杯”学科竞赛的通知", published_at=old_day, deadline=future_ddl),
            self._rec(28, "关于举办“算法杯”校内程序设计竞赛的校内通知", campus_only=True, deadline=future_ddl),
        ])
        with self.storage.connect() as db:
            rows = self.storage.competition_notice_snapshot(db)
        payload = build_competitions_payload(self.catalog, rows, {})
        titles = [item["title"] for item in payload["campus_extras"]]
        self.assertEqual(
            [
                "关于举办西南大学2026年“经管杯”商业案例分析大赛的通知",
                "关于开展2026年化学专业实验技能竞赛的通知",
            ],
            titles,
        )
        ics = competitions_calendar(payload).decode("utf-8")
        self.assertIn("UID:comp-extra-", ics)
        self.assertIn("经管杯", ics)
        self.assertNotIn("算法杯", ics)

    def test_status_effective_deadline_confidence_and_ics_folding(self):
        fixed_now = datetime(2026, 6, 15, 10, 0, tzinfo=SHANGHAI)
        mini_catalog = validate_catalog({
            "competitions": [
                {
                    "id": "both-future", "name": "双截止竞赛" + "超长名称" * 10, "short_name": "双截止",
                    "track": "algorithm", "organizer": "组委会", "official_url": "https://example.org/a",
                    "tags": ["cahe-84"], "audiences": ["undergrad"], "typical_months": [6],
                    "summary": "s", "match_patterns": {"include": ["双截止竞赛"], "exclude": []},
                },
                {
                    "id": "reg-closed-match-future", "name": "报名截止待赛", "short_name": "待赛",
                    "track": "algorithm", "organizer": "组委会", "official_url": "https://example.org/b",
                    "tags": ["cahe-84"], "audiences": ["undergrad"], "typical_months": [6],
                    "summary": "s", "match_patterns": {"include": ["报名截止待赛"], "exclude": []},
                },
                {
                    "id": "all-closed", "name": "已结束赛季", "short_name": "已结束",
                    "track": "algorithm", "organizer": "组委会", "official_url": "https://example.org/c",
                    "tags": ["cahe-84"], "audiences": ["undergrad"], "typical_months": [6],
                    "summary": "s", "match_patterns": {"include": ["已结束赛季"], "exclude": []},
                },
                {
                    "id": "seasonal-soon", "name": "即将迎来赛季", "short_name": "即将",
                    "track": "algorithm", "organizer": "组委会", "official_url": "https://example.org/d",
                    "tags": ["cahe-84"], "audiences": ["undergrad"], "typical_months": [7],
                    "summary": "s", "match_patterns": {"include": ["即将迎来赛季"], "exclude": []},
                },
                {
                    "id": "seasonal-far", "name": "远期周期赛", "short_name": "远期",
                    "track": "algorithm", "organizer": "组委会", "official_url": "https://example.org/e",
                    "tags": ["cahe-84"], "audiences": ["undergrad"], "typical_months": [12],
                    "summary": "s", "match_patterns": {"include": ["远期周期赛"], "exclude": []},
                },
            ]
        })
        rows = [{
            "id": "n-both", "title": "关于双截止竞赛校赛报名通知", "body_text": "",
            "published_at": "2026-06-10", "source_id": "swu-main", "source_name": "西南大学",
            "source_type": "school", "college": None, "url": "https://www.swu.edu.cn/info/1/1.htm",
            "visibility": "public", "detail_pending": 0, "notice_kind": "upcoming",
            "deadline": "2026-06-20 17:00", "event_date": None, "summary": "校内先截止",
        }]
        states = {
            "both-future": {
                "registration_deadline": "2026-06-28",
                "competition_date": "2026-07-10",
                "source_url": "https://example.org/a/2026",
                "confidence": "official_site",
                "last_ok_at": "2026-06-15T08:00:00+08:00",
            },
            "reg-closed-match-future": {
                "registration_deadline": "2026-06-10",
                "competition_date": "2026-06-25",
                "confidence": "official_site",
            },
            "all-closed": {
                "registration_deadline": "2026-06-01",
                "competition_date": "2026-06-05",
                "confidence": "official_site",
            },
        }
        payload = build_competitions_payload(mini_catalog, rows, states, instant=fixed_now)
        by_id = {c["id"]: c for c in payload["competitions"]}

        self.assertEqual("open", by_id["both-future"]["status"])
        self.assertEqual("2026-06-20 17:00", by_id["both-future"]["effective_deadline"])
        self.assertEqual("swu_official", by_id["both-future"]["confidence"])

        self.assertEqual("upcoming", by_id["reg-closed-match-future"]["status"])
        self.assertEqual("2026-06-25", by_id["reg-closed-match-future"]["effective_deadline"])
        self.assertEqual("official_site", by_id["reg-closed-match-future"]["confidence"])

        self.assertEqual("closed", by_id["all-closed"]["status"])
        self.assertEqual("2026-06-05", by_id["all-closed"]["effective_deadline"])
        self.assertEqual("catalog_fallback", by_id["all-closed"]["confidence"])

        self.assertEqual("upcoming", by_id["seasonal-soon"]["status"])
        self.assertIsNone(by_id["seasonal-soon"]["effective_deadline"])
        self.assertEqual("catalog_fallback", by_id["seasonal-soon"]["confidence"])

        self.assertEqual("seasonal", by_id["seasonal-far"]["status"])
        self.assertEqual(2, payload["stats"]["upcoming_deadlines_30d"])
        self.assertEqual(3, payload["stats"]["open_or_upcoming"])

        ics_bytes = competitions_calendar(payload, instant=fixed_now)
        self.assertTrue(ics_bytes.startswith(b"BEGIN:VCALENDAR\r\n"))
        self.assertTrue(ics_bytes.endswith(b'END:VCALENDAR\r\n'))
        self.assertIn(b"PRODID:-//MatchAll//SWU Notice Competitions//ZH", ics_bytes)
        self.assertIn(b"UID:comp-both-future-swu-ddl@swu-notice", ics_bytes)
        self.assertIn(b"UID:comp-both-future-reg-ddl@swu-notice", ics_bytes)
        self.assertIn(b"UID:comp-both-future-event@swu-notice", ics_bytes)
        self.assertTrue(all(len(line) <= 75 for line in ics_bytes.split(b"\r\n")))

    def test_historical_season_circular_windowing_and_monotonic_sort_december_and_midyear(self):
        # Circular contiguous block merging
        self.assertEqual([(12, 5, True)], historical_season_blocks([12, 1, 2, 3, 4, 5]))
        self.assertEqual([(4, 6, False), (10, 12, False)], historical_season_blocks([10, 11, 12, 4, 5, 6]))
        self.assertEqual([(9, 12, False)], historical_season_blocks([9, 10, 11, 12]))
        self.assertEqual([(11, 2, True), (6, 7, False)], historical_season_blocks([11, 12, 1, 2, 6, 7]))
        self.assertEqual((0, 12), historical_onset_info([12, 1, 2, 3, 4, 5], 12))
        self.assertEqual((9, 9), historical_onset_info([9, 10, 11, 12], 12))
        self.assertEqual((4, 4), historical_onset_info([10, 11, 12, 4, 5, 6], 12))
        self.assertEqual((2, 10), historical_onset_info([10, 11, 12, 4, 5, 6], 8))

        # December year-wrap (2026-12-18) against the full 68-entry catalog without live overrides
        dec_now = datetime(2026, 12, 18, 10, 0, tzinfo=SHANGHAI)
        dec_payload = build_competitions_payload(self.catalog, [], {}, instant=dec_now)
        dec_upcoming = [c for c in dec_payload["competitions"] if c["status"] == "upcoming"]
        dec_seasonal = [c for c in dec_payload["competitions"] if c["status"] == "seasonal"]

        # Exact upcoming set: Dec -> Jan (CAHE-84 then cis-ref) -> Feb; zero autumn tail-end leaks
        self.assertEqual(
            ["fwwb", "univ-ic", "datang-cup", "milan-design-week", "mcm-icm", "tipdm-teddy"],
            [c["id"] for c in dec_upcoming],
        )
        upcoming_dists = [historical_onset_info(c["typical_months"], 12)[0] for c in dec_upcoming]
        self.assertEqual([0, 1, 1, 1, 1, 2], upcoming_dists)

        # Autumn tail-end contests (9-12) and closing blocks (10-12, 11-12) must NOT be upcoming in Dec
        dec_by_id = {c["id"]: c for c in dec_payload["competitions"]}
        for excluded_id in ("icpc", "wutong-bigdata", "nccc", "h3c-cup", "lanqiao", "swu-hanhong-cup", "sw-innovation"):
            self.assertEqual("seasonal", dec_by_id[excluded_id]["status"], excluded_id)

        # Seasonal entries sort strictly monotonically by onset distance (3..11)
        seasonal_dists = [historical_onset_info(c["typical_months"], 12)[0] for c in dec_seasonal]
        self.assertEqual(sorted(seasonal_dists), seasonal_dists)
        self.assertGreaterEqual(seasonal_dists[0], 3)

        # Mid-year (2026-06-15): June starts (0) -> July (1) -> August (2), and April-started blocks are seasonal
        jun_now = datetime(2026, 6, 15, 10, 0, tzinfo=SHANGHAI)
        jun_payload = build_competitions_payload(self.catalog, [], {}, instant=jun_now)
        jun_by_id = {c["id"]: c for c in jun_payload["competitions"]}
        self.assertEqual("upcoming", jun_by_id["aic-global"]["status"])
        self.assertEqual("upcoming", jun_by_id["fltrp-etic"]["status"])
        self.assertEqual("seasonal", jun_by_id["cnsoftbei"]["status"])  # [4..8] started in April, not upcoming in June
        self.assertEqual("seasonal", jun_by_id["icpc"]["status"])  # [9..12] starts in Sep (dist 3)

        for status_group in ("upcoming", "seasonal"):
            group_items = [c for c in jun_payload["competitions"] if c["status"] == status_group]
            dists = [historical_onset_info(c["typical_months"], 6)[0] for c in group_items]
            self.assertEqual(sorted(dists), dists, status_group)
            if status_group == "upcoming":
                self.assertTrue(all(d <= 2 for d in dists))
            else:
                self.assertTrue(all(d >= 3 for d in dists))

        # Month-end Jan 31 check: circular month math never skips February (unlike +30 days)
        jan31_now = datetime(2026, 1, 31, 10, 0, tzinfo=SHANGHAI)
        jan31_payload = build_competitions_payload(self.catalog, [], {}, instant=jan31_now)
        jan31_by_id = {c["id"]: c for c in jan31_payload["competitions"]}
        self.assertEqual("upcoming", jan31_by_id["tipdm-teddy"]["status"])  # [2, 3, 4] starts in Feb (dist 1)
        self.assertEqual("upcoming", jan31_by_id["c4-gplt"]["status"])  # [3, 4] starts in Mar (dist 2)
        self.assertEqual("seasonal", jan31_by_id["cnsoftbei"]["status"])  # [4..8] starts in Apr (dist 3)

        # Within the same onset distance, SWU public notice outranks authority without breaking month monotonicity
        hanhong_row = {
            "id": "n-hanhong", "title": "关于组织开展西南大学第十届“含弘杯”学生课外学术科技作品竞赛的通知",
            "body_text": "", "published_at": "2026-10-31", "source_id": "swu-main", "source_name": "西南大学",
            "source_type": "school", "college": None, "url": "https://www.swu.edu.cn/info/1/999.htm",
            "visibility": "public", "detail_pending": 0, "notice_kind": "upcoming",
            "deadline": None, "event_date": None, "summary": "校内通知",
        }
        with_swu = build_competitions_payload(self.catalog, [hanhong_row], {}, instant=dec_now)
        seasonal_with_swu = [c for c in with_swu["competitions"] if c["status"] == "seasonal"]
        self.assertEqual("swu-hanhong-cup", seasonal_with_swu[0]["id"])
        dists_with_swu = [historical_onset_info(c["typical_months"], 12)[0] for c in seasonal_with_swu]
        self.assertEqual(sorted(dists_with_swu), dists_with_swu)


class CompetitionFetcherAndCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.storage = Storage(self.root / "private")
        self.output = self.root / "public"
        self.mini_catalog = validate_catalog({
            "competitions": [
                {
                    "id": "mcm-icm",
                    "name": "美国大学生数学建模竞赛（MCM/ICM）",
                    "short_name": "美赛",
                    "track": "math-data",
                    "organizer": "COMAP",
                    "official_url": "https://www.comap.com/contests/mcm-icm",
                    "notice_urls": ["https://www.comap.com/contests/mcm-icm"],
                    "feed_adapter": "official-html",
                    "tags": ["cis-ref"],
                    "audiences": ["undergrad"],
                    "typical_months": [1, 2],
                    "summary": "美赛说明",
                    "match_patterns": {"include": ["MCM/ICM"], "exclude": []},
                },
                {
                    "id": "icpc",
                    "name": "ICPC 国际大学生程序设计竞赛",
                    "short_name": "ICPC",
                    "track": "algorithm",
                    "organizer": "ICPC",
                    "official_url": "https://icpc.global/",
                    "notice_urls": ["https://icpc.global/"],
                    "feed_adapter": "clist",
                    "feed_config": {"clist_event_regex": "ICPC"},
                    "tags": ["cahe-84", "ceracu-28", "cis-ref"],
                    "audiences": ["undergrad"],
                    "typical_months": [10, 11],
                    "summary": "ICPC 说明",
                    "match_patterns": {"include": ["ICPC"], "exclude": []},
                },
            ]
        })

    def test_ssrf_guard_redirects_and_size_limit(self):
        for bad_url in (
            "http://example.org/contest",
            "https://user:pass@example.org/contest",
            "https://127.0.0.1/admin",
            "https://169.254.169.254/latest/meta-data/",
            "https://10.0.0.1/internal",
            "https://[::ffff:127.0.0.1]/loopback",
            "https://localhost/test",
            "https://service.internal/feed.json",
        ):
            with self.subTest(url=bad_url), self.assertRaises(CompetitionFetchError):
                validate_external_https_url(bad_url, dns_resolver=PUBLIC_DNS)

        with self.assertRaises(CompetitionFetchError):
            validate_external_https_url("https://rebind.example.org/", dns_resolver=PRIVATE_DNS)

        # Redirect to HTTP or private IP must be rejected; >3 redirects and >2 MiB body rejected.
        def handler(request):
            path = request.url.path
            if path == "/to-http":
                return httpx.Response(302, headers={"Location": "http://example.org/plain"})
            if path == "/to-private":
                return httpx.Response(302, headers={"Location": "https://127.0.0.1/secret"})
            if path.startswith("/loop/"):
                hop = int(path.rsplit("/", 1)[1])
                return httpx.Response(302, headers={"Location": f"/loop/{hop + 1}"})
            if path == "/huge":
                return httpx.Response(200, content=b"x" * (2 * 1024 * 1024 + 10))
            return httpx.Response(200, text="ok")

        client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
        self.addCleanup(client.close)
        fetcher = CompetitionFetcher(http_client=client, dns_resolver=PUBLIC_DNS, min_host_delay=0)
        for path in ("/to-http", "/to-private", "/loop/0", "/huge"):
            with self.subTest(path=path), self.assertRaises(CompetitionFetchError):
                fetcher.safe_get_bytes(client, f"https://example.org{path}")

    def test_cn_en_deterministic_date_parser(self):
        ref = date(2026, 12, 18)
        cn = parse_schedule_dates(
            "发布时间：2026-12-10\n报名时间：2027年3月1日—4月15日 17:00。\n初赛时间：2027年5月20日。",
            reference_date=ref,
        )
        self.assertEqual("2027-04-15 17:00", cn["registration_deadline"])
        self.assertEqual("2027-05-20", cn["competition_date"])
        self.assertEqual("2027", cn["season_label"])

        en1 = parse_schedule_dates(
            "Published on December 1, 2026. Registration Deadline: February 5, 2027. Contest Dates: Feb 12-16, 2027.",
            reference_date=ref,
        )
        self.assertEqual("2027-02-05", en1["registration_deadline"])
        self.assertEqual("2027-02-12", en1["competition_date"])

        en2 = parse_schedule_dates(
            "Registration dates: January 10, 2027 - February 5, 2027. Contest window: 12 February 2027.",
            reference_date=ref,
        )
        self.assertEqual("2027-02-05", en2["registration_deadline"])
        self.assertEqual("2027-02-12", en2["competition_date"])

        en3 = parse_schedule_dates(
            "Register by 5 Feb 2027. Competition window: Jan 29 - Feb 2, 2027. Archive 2019-01-01.",
            reference_date=ref,
        )
        self.assertEqual("2027-02-05", en3["registration_deadline"])
        self.assertEqual("2027-01-29", en3["competition_date"])

    def test_direct_mode_hash_cache_grounded_ai_isolation_clist_and_error_preservation(self):
        future_reg = (now().date() + timedelta(days=20)).isoformat()
        future_evt = (now().date() + timedelta(days=35)).isoformat()
        mcm_html = f"<html><body><h1>MCM/ICM</h1><p>Final cutoff for teams is {future_reg}; match starts {future_evt}.</p></body></html>"

        call_counts = {"mcm": 0, "clist": 0}
        fail_mcm = [False]

        def handler(request):
            if request.url.host == "www.comap.com":
                call_counts["mcm"] += 1
                if fail_mcm[0]:
                    return httpx.Response(503)
                return httpx.Response(200, text=mcm_html, headers={"Content-Type": "text/html"})
            if request.url.host == "clist.by":
                call_counts["clist"] += 1
                self.assertEqual("ApiKey demo-user:demo-key", request.headers.get("Authorization"))
                return httpx.Response(200, json={
                    "objects": [
                        {"event": "ICPC Asia Regional", "start": f"{future_evt}T01:00:00Z", "href": "https://icpc.global/regionals"},
                    ]
                })
            return httpx.Response(404)

        ai_client = Mock()
        # Return grounded registration_deadline, ungrounded hallucinated competition_date, and bad external URL
        ai_client.chat.completions.create.return_value.choices = [
            Mock(message=Mock(content=json.dumps({
                "registration_deadline": future_reg,
                "registration_quote": f"Final cutoff for teams is {future_reg}",
                "competition_date": "2099-12-31",
                "competition_quote": "hallucinated quote not on page",
                "season_label": future_reg[:4],
                "announcement_url": "https://evil.example.net/phish",
                "summary_note": "官网已开放组队注册",
            })))
        ]

        client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
        self.addCleanup(client.close)
        fetcher = CompetitionFetcher(
            http_client=client,
            ai_client=ai_client,
            ai_batch=15,
            clist_username="demo-user",
            clist_api_key="demo-key",
            dns_resolver=PUBLIC_DNS,
            min_host_delay=0,
        )

        # First sync: calls AI once (since no deterministic reg keyword), grounds reg_ddl, rejects hallucinated date/url
        res1 = fetcher.sync_direct(self.storage, self.mini_catalog)
        self.assertEqual(2, res1["updated"])
        self.assertEqual(1, res1["ai_calls"])
        # CRITICAL ANTI-GOAL: never writes ai-observation.json
        self.assertFalse((self.root / "private" / "ai-observation.json").exists())

        states1 = self.storage.competition_states()
        self.assertEqual(future_reg, states1["mcm-icm"]["registration_deadline"])
        self.assertIsNone(states1["mcm-icm"]["competition_date"])
        self.assertEqual("https://www.comap.com/contests/mcm-icm", states1["mcm-icm"]["source_url"])
        self.assertEqual(1, states1["mcm-icm"]["initialized"])
        self.assertEqual(f"{future_evt} 09:00", states1["icpc"]["competition_date"])

        # Second sync with unchanged HTML: content-hash cache skips AI call completely
        res2 = fetcher.sync_direct(self.storage, self.mini_catalog)
        self.assertEqual(1, res2["cached"])
        self.assertEqual(0, res2["ai_calls"])
        ai_client.chat.completions.create.assert_called_once()

        # Third sync with HTTP 503 on COMAP: preserves last known good dates & increments fail_count
        fail_mcm[0] = True
        res3 = fetcher.sync_direct(self.storage, self.mini_catalog)
        self.assertEqual(1, res3["errors"])
        states3 = self.storage.competition_states()
        self.assertEqual(future_reg, states3["mcm-icm"]["registration_deadline"])
        self.assertEqual(1, states3["mcm-icm"]["fail_count"])
        self.assertEqual("HTTP 503", states3["mcm-icm"]["last_error"])

    def test_feed_mode_and_export_feed_seed_feed_cli_without_sqlite(self):
        future_reg = (now().date() + timedelta(days=15)).isoformat()
        future_evt = (now().date() + timedelta(days=25)).isoformat()
        mcm_html = f"<html><body>Registration Deadline: {future_reg}. Contest Dates: {future_evt}.</body></html>"

        def direct_handler(request):
            if request.url.host == "www.comap.com":
                return httpx.Response(200, text=mcm_html, headers={"Content-Type": "text/html"})
            return httpx.Response(404)

        client = httpx.Client(transport=httpx.MockTransport(direct_handler), follow_redirects=False)
        self.addCleanup(client.close)
        fetcher = CompetitionFetcher(http_client=client, dns_resolver=PUBLIC_DNS, min_host_delay=0)

        feed_path = self.root / "feeds" / "official-schedules.json"
        out1 = fetcher.export_feed(self.mini_catalog, feed_path)
        self.assertEqual("export-feed", out1["mode"])
        self.assertTrue(feed_path.is_file())
        feed_data = json.loads(feed_path.read_text(encoding="utf-8"))
        self.assertEqual(1, feed_data["schema_version"])
        self.assertEqual(future_reg, feed_data["items"]["mcm-icm"]["registration_deadline"])

        # Re-running with --seed-feed hits content-hash cache
        feed_path2 = self.root / "feeds" / "official-schedules-2.json"
        out2 = fetcher.export_feed(self.mini_catalog, feed_path2, seed_feed=feed_path)
        self.assertEqual(1, out2["cached"])

        # Pull feed via COMPETITION_FEED_URL (1 HTTPS GET) and merge into SQLite
        feed_bytes = feed_path.read_bytes()
        feed_requests = []

        def feed_handler(request):
            feed_requests.append(str(request.url))
            return httpx.Response(200, content=feed_bytes, headers={"Content-Type": "application/json"})

        feed_client = httpx.Client(transport=httpx.MockTransport(feed_handler), follow_redirects=False)
        self.addCleanup(feed_client.close)
        feed_fetcher = CompetitionFetcher(
            feed_url="https://feeds.example.org/official-schedules.json",
            http_client=feed_client,
            dns_resolver=PUBLIC_DNS,
            min_host_delay=0,
        )
        env = {"DATA_DIR": str(self.root / "private"), "PUBLIC_DIR": str(self.output)}
        with patch.dict(os.environ, env):
            settings = Settings()
            mailer = Mailer(self.storage, {})
            summary = sync_competitions(
                settings, self.storage, mailer, no_mail=True, fetcher=feed_fetcher, catalog=self.mini_catalog
            )
        self.assertEqual("feed", summary["mode"])
        self.assertEqual(1, summary["merged"])
        self.assertEqual(["https://feeds.example.org/official-schedules.json"], feed_requests)
        self.assertTrue((self.output / "competitions.json").is_file())
        self.assertTrue((self.output / "competitions.ics").is_file())

        # CLI --export-feed runs without needing SQLite or profile.yaml
        empty_cfg = self.root / "empty-cfg"
        empty_cfg.mkdir()
        cli_feed = self.root / "cli-feed.json"
        stdout = io.StringIO()
        with patch.dict(os.environ, {"DATA_DIR": str(self.root / "no-db"), "SWU_NOTICE_CONFIG_DIR": str(empty_cfg)}), \
             patch("swu_notice.cli.CompetitionFetcher.from_settings", return_value=fetcher), \
             patch("swu_notice.cli.load_catalog", return_value=self.mini_catalog), \
             redirect_stdout(stdout):
            rc = main(["sync-competitions", "--export-feed", str(cli_feed), "--seed-feed", str(feed_path)])
        self.assertEqual(0, rc)
        self.assertTrue(cli_feed.is_file())
        self.assertFalse((self.root / "no-db" / "swu_notice.db").exists())
        self.assertEqual("export-feed", json.loads(stdout.getvalue())["mode"])


if __name__ == "__main__":
    unittest.main()
