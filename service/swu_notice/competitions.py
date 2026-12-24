"""Curated competition catalog loader, SWU notice linker, and competitions.json/.ics builder."""

import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unicodedata import normalize
from urllib.parse import urlencode, urlsplit

from .analyzer import (
    EXPLICIT_NOTICE_SUFFIX,
    REPORT_DECISIVE_TITLE,
    REPORT_HARD_TITLE,
    normalize_deadline,
)
from .config import DEFAULT_CONFIG, SHANGHAI, load_yaml, now
from .fetcher import filter_vsb_query, public_campus_url
from .storage import CAMPUS_ONLY, PRIVATE_ONLY, PUBLIC, visibility_level

DISCLAIMER = "非官方学科竞赛索引，竞赛级别、保研/综测认定与最终时间请以学校、学院及赛事官网为准。"

TRACKS = (
    {"id": "innovation", "label": "创新创业"},
    {"id": "algorithm", "label": "算法与程序设计"},
    {"id": "math-data", "label": "数学建模与数据科学"},
    {"id": "software", "label": "软件与计算机应用"},
    {"id": "ai-robotics", "label": "人工智能与机器人"},
    {"id": "systems-hardware", "label": "系统、硬件与物联网"},
    {"id": "security", "label": "网络与信息安全"},
    {"id": "general-academic", "label": "跨学科通用白名单"},
)
TAGS = (
    {"id": "cahe-84", "label": "高教学会白名单"},
    {"id": "ceracu-28", "label": "计算机竞赛指数"},
    {"id": "cis-ref", "label": "计信/软件参考"},
    {"id": "grad-series", "label": "研究生创新实践"},
    {"id": "swu-campus", "label": "西大校级赛事"},
    {"id": "beginner", "label": "新手友好"},
)
TRACK_IDS = frozenset(item["id"] for item in TRACKS)
TAG_IDS = frozenset(item["id"] for item in TAGS)
AUDIENCE_IDS = frozenset({"undergrad", "master", "phd"})
FEED_ADAPTERS = frozenset({"none", "official-html", "rss", "clist"})
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")

COMPETITION_TITLE_CUE = re.compile(
    r"竞赛|大赛|挑战杯|大创|建模|杯|赛|程序设计|创新创业|创客|算法|机器人|作品展|设计展|训练计划",
    re.I,
)
CAMPUS_EXTRA_INCLUDE = re.compile(
    r"(?:学科|专业|科技|创新|创业|实验|技能|建模|设计|调研|案例|科普|算法|编程|机器人|人工智能|AI|外语|翻译|师范生|教学技能)"
    r"[\u4e00-\u9fffA-Za-z0-9]{0,12}(?:竞赛|大赛)"
    r"|[“\"「『][^”\"」』]{1,10}杯[”\"」』]",
    re.I,
)
CAMPUS_EXTRA_EXCLUDE = re.compile(
    r"教师教学|青年教师|辅导员|教职工|包饺子|歌手|合唱|朗诵|寝室|宿舍|摄影|书法|运动会|球赛|辩论|风采大赛|简历大赛|征文"
)


def safe_https_url(value):
    """Validate and normalize a strict public https:// URL without credentials."""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or any(ch.isspace() or ch in '<>"\\' or ord(ch) < 32 for ch in raw):
        return None
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if (
        parts.scheme.lower() != "https"
        or not host
        or "." not in host
        or parts.username is not None
        or parts.password is not None
        or parts.port == 0
    ):
        return None
    return raw


def _local_time(value):
    instant = datetime.fromisoformat(value)
    return instant.astimezone(SHANGHAI) if instant.tzinfo else instant.replace(tzinfo=SHANGHAI)


def _deadline_instant(value):
    if not isinstance(value, str) or not value.strip():
        return None
    cleaned = value.strip()
    try:
        if len(cleaned) == 10:
            return _local_time(cleaned + "T23:59:59")
        return _local_time(cleaned)
    except (ValueError, OverflowError):
        return None


def _calendar_start(value):
    if not isinstance(value, str) or not value.strip():
        return None
    cleaned = value.strip()
    try:
        if len(cleaned) == 10:
            day = date.fromisoformat(cleaned)
            return day, [
                f"DTSTART;VALUE=DATE:{day:%Y%m%d}",
                f"DTEND;VALUE=DATE:{day + timedelta(days=1):%Y%m%d}",
            ]
        instant = datetime.fromisoformat(cleaned)
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=SHANGHAI)
        day = instant.astimezone(SHANGHAI).date()
        instant = instant.astimezone(timezone.utc)
        return day, [f"DTSTART:{instant:%Y%m%dT%H%M%SZ}"]
    except (ValueError, OverflowError):
        return None


def _ical_text(value):
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", "\\n")
        .replace(";", "\\;")
        .replace(",", "\\,")
    )


def _fold_ical_line(line):
    segments, segment = [], ""
    size = 0
    for char in line:
        length = len(char.encode("utf-8"))
        if size + length > 75:
            segments.append(segment)
            segment, size = " ", 1
        segment += char
        size += length
    return "\r\n".join([*segments, segment])


def _restricted_link(url):
    parsed = urlsplit((url or "").strip())
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme not in ("http", "https")
        or parsed.username
        or parsed.password
        or not (host == "swu.edu.cn" or host.endswith(".swu.edu.cn"))
    ):
        return "https://www.swu.edu.cn/tzgg.htm"
    query = filter_vsb_query(parsed.query) if parsed.path.lower().endswith(".jsp") else []
    return parsed._replace(netloc=host, query=urlencode(query), fragment="").geturl()


def _restricted_notice_url(row):
    stored_public = row.get("public_url")
    target = stored_public or row.get("url")
    if stored_public:
        pub_parts = urlsplit(stored_public)
        if pub_parts.path.lower().endswith(".jsp") and not pub_parts.query:
            recomputed = public_campus_url(row.get("url"))
            rec_parts = urlsplit(recomputed)
            if (
                rec_parts.scheme == pub_parts.scheme.lower()
                and (rec_parts.hostname or "").lower() == (pub_parts.hostname or "").lower()
                and rec_parts.path == pub_parts.path
                and rec_parts.query
            ):
                target = recomputed
    return _restricted_link(target)


def _parse_iso_day(value):
    if not isinstance(value, str) or len(value.strip()) < 10:
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def validate_catalog(data):
    """Validate competitions.yaml payload and return normalized catalog entries."""
    if not isinstance(data, dict) or not isinstance(data.get("competitions"), list):
        raise ValueError("competitions.yaml 必须包含 competitions 列表")
    entries = []
    seen_ids = set()
    for raw in data["competitions"]:
        if not isinstance(raw, dict):
            raise ValueError("竞赛条目必须为字典")
        comp_id = str(raw.get("id") or "").strip()
        if not SLUG_RE.fullmatch(comp_id):
            raise ValueError(f"无效的竞赛 ID: {comp_id!r}")
        if comp_id in seen_ids:
            raise ValueError(f"重复的竞赛 ID: {comp_id}")
        seen_ids.add(comp_id)

        name = str(raw.get("name") or "").strip()
        short_name = str(raw.get("short_name") or name).strip()
        organizer = str(raw.get("organizer") or "").strip()
        summary = str(raw.get("summary") or "").strip()
        team_size = str(raw.get("team_size") or "").strip()
        if not name or not organizer or not summary:
            raise ValueError(f"竞赛 {comp_id} 缺少 name/organizer/summary")

        track = str(raw.get("track") or "").strip()
        if track not in TRACK_IDS:
            raise ValueError(f"竞赛 {comp_id} 包含无效赛道: {track!r}")

        official_url = safe_https_url(raw.get("official_url"))
        if not official_url:
            raise ValueError(f"竞赛 {comp_id} 的 official_url 必须为合法 HTTPS 地址")

        raw_notice_urls = raw.get("notice_urls") or []
        if not isinstance(raw_notice_urls, list):
            raise ValueError(f"竞赛 {comp_id} 的 notice_urls 必须为列表")
        notice_urls = []
        for url in raw_notice_urls:
            valid = safe_https_url(url)
            if not valid:
                raise ValueError(f"竞赛 {comp_id} 包含非法 notice_url: {url!r}")
            notice_urls.append(valid)

        feed_adapter = str(raw.get("feed_adapter") or "none").strip()
        if feed_adapter not in FEED_ADAPTERS:
            raise ValueError(f"竞赛 {comp_id} 包含无效 feed_adapter: {feed_adapter!r}")
        feed_config = raw.get("feed_config") or {}
        if not isinstance(feed_config, dict):
            raise ValueError(f"竞赛 {comp_id} 的 feed_config 必须为字典")

        tags = [str(t).strip() for t in (raw.get("tags") or []) if str(t).strip()]
        invalid_tags = [t for t in tags if t not in TAG_IDS]
        if invalid_tags:
            raise ValueError(f"竞赛 {comp_id} 包含无效标签: {invalid_tags}")

        audiences = [str(a).strip() for a in (raw.get("audiences") or []) if str(a).strip()]
        invalid_audiences = [a for a in audiences if a not in AUDIENCE_IDS]
        if invalid_audiences:
            raise ValueError(f"竞赛 {comp_id} 包含无效受众: {invalid_audiences}")

        aliases = [str(a).strip() for a in (raw.get("aliases") or []) if str(a).strip()]
        colleges = [str(c).strip() for c in (raw.get("colleges") or []) if str(c).strip()]

        typical_months = raw.get("typical_months") or []
        if (
            not isinstance(typical_months, list)
            or not typical_months
            or any(type(m) is not int or not (1 <= m <= 12) for m in typical_months)
        ):
            raise ValueError(f"竞赛 {comp_id} 的 typical_months 必须为 1–12 的整数列表")

        patterns = raw.get("match_patterns") or {}
        if not isinstance(patterns, dict):
            raise ValueError(f"竞赛 {comp_id} 的 match_patterns 必须为字典")
        include_raw = [str(p) for p in (patterns.get("include") or []) if str(p).strip()]
        exclude_raw = [str(p) for p in (patterns.get("exclude") or []) if str(p).strip()]
        if not include_raw:
            raise ValueError(f"竞赛 {comp_id} 至少需要一个 match_patterns.include 规则")
        try:
            include_compiled = tuple(re.compile(pat, re.I) for pat in include_raw)
            exclude_compiled = tuple(re.compile(pat, re.I) for pat in exclude_raw)
        except re.error as exc:
            raise ValueError(f"竞赛 {comp_id} 的正则无效: {exc}") from exc

        entries.append(
            {
                "id": comp_id,
                "name": name,
                "short_name": short_name,
                "aliases": aliases,
                "track": track,
                "organizer": organizer,
                "official_url": official_url,
                "notice_urls": notice_urls,
                "feed_adapter": feed_adapter,
                "feed_config": dict(feed_config),
                "tags": tags,
                "audiences": audiences,
                "colleges": colleges,
                "team_size": team_size,
                "typical_months": list(typical_months),
                "summary": summary,
                "match_patterns": {"include": include_raw, "exclude": exclude_raw},
                "_include_re": include_compiled,
                "_exclude_re": exclude_compiled,
            }
        )
    return entries


def resolve_catalog_path(config_dir=None):
    """Locate competitions.yaml in configured config_dir with bundled fallback."""
    candidate_dir = Path(config_dir) if config_dir is not None else Path(
        os.getenv("SWU_NOTICE_CONFIG_DIR", str(DEFAULT_CONFIG))
    )
    primary = candidate_dir / "competitions.yaml"
    if primary.is_file():
        return primary
    fallback = DEFAULT_CONFIG / "competitions.yaml"
    if fallback.is_file():
        return fallback
    return primary


def load_catalog(path=None, *, config_dir=None):
    """Load and validate competitions.yaml."""
    target = Path(path) if path is not None else resolve_catalog_path(config_dir=config_dir)
    return validate_catalog(load_yaml(target))


def _ensure_compiled(catalog):
    """Allow passing either validated catalog entries or raw YAML dicts."""
    if catalog and "_include_re" in catalog[0]:
        return catalog
    return validate_catalog({"competitions": list(catalog)})


def _is_title_only_report(title):
    text = (title or "").strip()
    if not text:
        return True
    return bool(
        (REPORT_DECISIVE_TITLE.search(text) or REPORT_HARD_TITLE.search(text))
        and not EXPLICIT_NOTICE_SUFFIX.search(text)
    )


def _matches_entry(comp, title_norm, body_norm, *, allow_body):
    for exc_re in comp["_exclude_re"]:
        if exc_re.search(title_norm):
            return False
    for inc_re in comp["_include_re"]:
        if inc_re.search(title_norm):
            return True
    if not allow_body or not body_norm or not COMPETITION_TITLE_CUE.search(title_norm):
        return False
    combined = f"{title_norm}\n{body_norm}"
    for exc_re in comp["_exclude_re"]:
        if exc_re.search(combined):
            return False
    return any(inc_re.search(combined) for inc_re in comp["_include_re"])


def match_notice_to_competitions(row, catalog):
    """Match a single notice row against catalog entries while strictly enforcing visibility boundaries."""
    compiled = _ensure_compiled(catalog)
    visibility = visibility_level(row)
    if visibility == PRIVATE_ONLY:
        return []
    restricted = visibility == CAMPUS_ONLY or bool(row.get("detail_pending"))
    raw_title = (row.get("title") or "").strip()
    title_norm = normalize("NFKC", raw_title)
    if not title_norm:
        return []

    if restricted:
        # Strict privacy boundary: NEVER inspect body_text, summary, deadline, event_date, or notice_kind.
        if _is_title_only_report(raw_title):
            return []
        return [comp["id"] for comp in compiled if _matches_entry(comp, title_norm, "", allow_body=False)]

    notice_kind = row.get("notice_kind") or "upcoming"
    if notice_kind not in ("upcoming", "publicity"):
        return []
    body_norm = normalize("NFKC", (row.get("body_text") or "")[:400])
    return [comp["id"] for comp in compiled if _matches_entry(comp, title_norm, body_norm, allow_body=True)]


def _project_swu_notice(row, *, restricted):
    if restricted:
        return {
            "id": row["id"],
            "title": row["title"],
            "published_at": row.get("published_at"),
            "source_name": row["source_name"],
            "college": row.get("college"),
            "url": _restricted_notice_url(row),
            "campus_only": True,
        }
    notice_kind = row.get("notice_kind") or "upcoming"
    event_date = row.get("event_date") if _calendar_start(row.get("event_date")) is not None else None
    return {
        "id": row["id"],
        "title": row["title"],
        "published_at": row.get("published_at"),
        "source_name": row["source_name"],
        "college": row.get("college"),
        "url": row["url"],
        "campus_only": False,
        "notice_kind": notice_kind,
        "deadline": row.get("deadline"),
        "event_date": event_date,
        "summary": row.get("summary") or "",
    }


def _swu_notice_sort_key(item, instant):
    pub = item.get("published_at") or "0000-00-00"
    if item["campus_only"]:
        return (4, "9999-12-31", _reverse_iso(pub), item["id"])
    kind = item.get("notice_kind")
    ddl_dt = _deadline_instant(item.get("deadline"))
    evt_dt = _deadline_instant(item.get("event_date"))
    if kind == "upcoming" and ddl_dt is not None and ddl_dt >= instant:
        return (0, ddl_dt.isoformat(), _reverse_iso(pub), item["id"])
    if kind == "upcoming" and (evt_dt is not None and evt_dt >= instant or ddl_dt is None):
        return (1, evt_dt.isoformat() if evt_dt else "9999-12-31", _reverse_iso(pub), item["id"])
    if kind == "publicity":
        return (2, "9999-12-31", _reverse_iso(pub), item["id"])
    return (3, "9999-12-31", _reverse_iso(pub), item["id"])


def _reverse_iso(value):
    return "".join(chr(127 - ord(ch)) if ord(ch) < 127 else ch for ch in (value or ""))


def collect_campus_extras(rows, matched_ids, *, instant=None, days=120, limit=40):
    """Collect uncatalogued public SWU student academic competition notices from the past 120 days."""
    current = (instant or now()).astimezone(SHANGHAI)
    cutoff = (current.date() - timedelta(days=days - 1)).isoformat()
    extras = []
    for row in rows:
        if row["id"] in matched_ids:
            continue
        visibility = visibility_level(row)
        if visibility != PUBLIC or bool(row.get("detail_pending")):
            continue
        notice_kind = row.get("notice_kind") or "upcoming"
        if notice_kind not in ("upcoming", "publicity"):
            continue
        row_date = row.get("published_at") or (row.get("fetched_at") or "")[:10]
        if row_date < cutoff:
            continue
        title = normalize("NFKC", (row.get("title") or "").strip())
        if not title or not CAMPUS_EXTRA_INCLUDE.search(title) or CAMPUS_EXTRA_EXCLUDE.search(title):
            continue
        event_date = row.get("event_date") if _calendar_start(row.get("event_date")) is not None else None
        extras.append(
            {
                "id": row["id"],
                "title": row["title"],
                "published_at": row.get("published_at"),
                "source_id": row["source_id"],
                "source_name": row["source_name"],
                "source_type": row["source_type"],
                "college": row.get("college"),
                "url": row["url"],
                "notice_kind": notice_kind,
                "deadline": row.get("deadline"),
                "event_date": event_date,
                "summary": row.get("summary") or "",
                "category": row.get("category") or "其他",
                "audience": row.get("audience") or "",
            }
        )

    def sort_key(item):
        ddl_dt = _deadline_instant(item.get("deadline"))
        evt_dt = _deadline_instant(item.get("event_date"))
        pub = item.get("published_at") or "0000-00-00"
        if ddl_dt is not None and ddl_dt >= current:
            return (0, ddl_dt.isoformat(), _reverse_iso(pub), item["id"])
        if evt_dt is not None and evt_dt >= current:
            return (1, evt_dt.isoformat(), _reverse_iso(pub), item["id"])
        return (2, "9999-12-31", _reverse_iso(pub), item["id"])

    extras.sort(key=sort_key)
    return extras[:limit]


def _pick_date(values, instant):
    """Pick earliest future date, else most recent expired date within 60 days."""
    parsed = []
    for raw in values:
        dt = _deadline_instant(raw)
        if dt is not None:
            parsed.append((dt, raw))
    future = [pair for pair in parsed if pair[0] >= instant]
    if future:
        return min(future, key=lambda pair: pair[0])[1]
    recent_cutoff = instant - timedelta(days=60)
    recent_past = [pair for pair in parsed if recent_cutoff <= pair[0] < instant]
    if recent_past:
        return max(recent_past, key=lambda pair: pair[0])[1]
    return None


STATUS_PRIORITY = {
    "open": 0,
    "upcoming": 1,
    "seasonal": 2,
    "closed": 3,
}


def historical_season_blocks(typical_months):
    """Group typical_months (1..12) into contiguous circular blocks [(start, end, wraps), ...]."""
    months = sorted({m for m in (typical_months or ()) if type(m) is int and 1 <= m <= 12})
    if not months:
        return []
    if len(months) == 12:
        return [(1, 12, False)]
    runs = []
    for month in months:
        if runs and runs[-1][-1] + 1 == month:
            runs[-1].append(month)
        else:
            runs.append([month])
    if len(runs) > 1 and runs[0][0] == 1 and runs[-1][-1] == 12:
        merged = runs[-1] + runs[0]
        return [(merged[0], merged[-1], True)] + [(run[0], run[-1], False) for run in runs[1:-1]]
    return [(run[0], run[-1], False) for run in runs]


def historical_onset_info(typical_months, current_month):
    """Return (distance_0_to_11, start_month) for the nearest upcoming historical season start."""
    if type(current_month) is not int or not (1 <= current_month <= 12):
        return None
    months = {m for m in (typical_months or ()) if type(m) is int and 1 <= m <= 12}
    if not months:
        return None
    if len(months) == 12:
        return (0, current_month)
    blocks = historical_season_blocks(months)
    best = min(blocks, key=lambda blk: ((blk[0] - current_month) % 12, blk[0]))
    return ((best[0] - current_month) % 12, best[0])


def _authority_rank(tags):
    tag_set = set(tags or ())
    if "cahe-84" in tag_set and "ceracu-28" in tag_set:
        return 0
    if "cahe-84" in tag_set:
        return 1
    if "ceracu-28" in tag_set:
        return 2
    if tag_set & {"swu-campus", "cis-ref", "grad-series"}:
        return 3
    return 4


def _swu_notice_tier(swu_notices):
    if any(not item.get("campus_only") for item in swu_notices):
        return 2
    return 1 if swu_notices else 0


def _in_typical_window(typical_months, today):
    """True only when a historical season block starts within [m0, m0+1, m0+2] circularly."""
    onset = historical_onset_info(typical_months, today.month)
    return onset is not None and onset[0] <= 2


def build_competitions_payload(catalog, notice_rows, states, *, generated_at=None, instant=None):
    """Assemble the schema_version=1 competitions.json payload."""
    compiled = _ensure_compiled(catalog)
    current = (instant or now()).astimezone(SHANGHAI)
    today = current.date()
    stamp = generated_at or current.astimezone(timezone.utc).isoformat(timespec="seconds")
    states = states or {}

    linked = {comp["id"]: [] for comp in compiled}
    matched_notice_ids = set()
    for row in notice_rows:
        visibility = visibility_level(row)
        if visibility == PRIVATE_ONLY:
            continue
        restricted = visibility == CAMPUS_ONLY or bool(row.get("detail_pending"))
        matches = match_notice_to_competitions(row, compiled)
        if not matches:
            continue
        matched_notice_ids.add(row["id"])
        projected = _project_swu_notice(row, restricted=restricted)
        for comp_id in matches:
            linked[comp_id].append(projected)

    campus_extras = collect_campus_extras(notice_rows, matched_notice_ids, instant=current)

    ranked_competitions = []
    recent_cutoff = current - timedelta(days=60)
    horizon_30d = current + timedelta(days=30)
    upcoming_deadlines_30d = 0
    open_or_upcoming = 0
    with_swu_notice = 0

    for catalog_index, comp in enumerate(compiled):
        comp_id = comp["id"]
        swu_list = sorted(linked[comp_id], key=lambda item: _swu_notice_sort_key(item, current))[:6]
        if swu_list:
            with_swu_notice += 1

        # Only confirmed public upcoming notices may populate SWU deadlines or promote status/confidence.
        public_upcoming = [
            item for item in swu_list
            if not item["campus_only"] and item.get("notice_kind") == "upcoming"
        ]
        swu_deadline = _pick_date([item.get("deadline") for item in public_upcoming], current)
        swu_event_date = _pick_date([item.get("event_date") for item in public_upcoming], current)

        has_open_public_swu = False
        has_live_public_swu = False
        for item in public_upcoming:
            ddl_dt = _deadline_instant(item.get("deadline"))
            evt_dt = _deadline_instant(item.get("event_date"))
            if ddl_dt is not None and ddl_dt >= current:
                has_open_public_swu = True
                has_live_public_swu = True
            if evt_dt is not None and evt_dt >= current:
                has_live_public_swu = True
            pub_day = _parse_iso_day(item.get("published_at"))
            if (
                pub_day is not None
                and (today - pub_day).days <= 45
                and ddl_dt is None
                and (evt_dt is None or evt_dt >= current)
            ):
                has_open_public_swu = True
                has_live_public_swu = True

        state = states.get(comp_id) or {}
        reg_deadline = normalize_deadline(state.get("registration_deadline"))
        comp_date = normalize_deadline(state.get("competition_date"))
        season_label = (state.get("season_label") or "").strip() or None
        source_url = safe_https_url(state.get("source_url"))
        summary_note = (state.get("summary_note") or "").strip() or None
        official_checked_at = state.get("last_ok_at") or state.get("fetched_at") or None

        swu_ddl_dt = _deadline_instant(swu_deadline)
        swu_evt_dt = _deadline_instant(swu_event_date)
        reg_ddl_dt = _deadline_instant(reg_deadline)
        comp_evt_dt = _deadline_instant(comp_date)

        future_deadlines = [
            (dt, val) for dt, val in ((swu_ddl_dt, swu_deadline), (reg_ddl_dt, reg_deadline))
            if dt is not None and dt >= current
        ]
        future_events = [
            (dt, val) for dt, val in ((swu_evt_dt, swu_event_date), (comp_evt_dt, comp_date))
            if dt is not None and dt >= current
        ]
        recent_expired = [
            (dt, val)
            for dt, val in (
                (swu_ddl_dt, swu_deadline),
                (reg_ddl_dt, reg_deadline),
                (swu_evt_dt, swu_event_date),
                (comp_evt_dt, comp_date),
            )
            if dt is not None and recent_cutoff <= dt < current
        ]

        if future_deadlines:
            effective_deadline = min(future_deadlines, key=lambda pair: pair[0])[1]
        elif future_events:
            effective_deadline = min(future_events, key=lambda pair: pair[0])[1]
        elif recent_expired:
            effective_deadline = max(recent_expired, key=lambda pair: pair[0])[1]
        else:
            effective_deadline = None

        onset = historical_onset_info(comp["typical_months"], today.month)

        if future_deadlines or has_open_public_swu:
            status = "open"
        elif future_events:
            status = "upcoming"
        elif recent_expired:
            status = "closed"
        elif onset is not None and onset[0] <= 2:
            status = "upcoming"
        else:
            status = "seasonal"

        if status in ("open", "upcoming"):
            open_or_upcoming += 1

        eff_dt = _deadline_instant(effective_deadline)
        if eff_dt is not None and current <= eff_dt <= horizon_30d:
            upcoming_deadlines_30d += 1

        has_future_official_date = (
            (reg_ddl_dt is not None and reg_ddl_dt >= current)
            or (comp_evt_dt is not None and comp_evt_dt >= current)
        )
        if has_live_public_swu:
            confidence = "swu_official"
        elif has_future_official_date:
            confidence = "official_site"
        else:
            confidence = "catalog_fallback"

        entry = {
            "id": comp_id,
            "name": comp["name"],
            "short_name": comp["short_name"],
            "aliases": list(comp["aliases"]),
            "track": comp["track"],
            "organizer": comp["organizer"],
            "official_url": comp["official_url"],
            "tags": list(comp["tags"]),
            "audiences": list(comp["audiences"]),
            "colleges": list(comp["colleges"]),
            "team_size": comp["team_size"],
            "typical_months": list(comp["typical_months"]),
            "summary": comp["summary"],
            "status": status,
            "registration_deadline": reg_deadline,
            "competition_date": comp_date,
            "season_label": season_label,
            "source_url": source_url,
            "summary_note": summary_note,
            "swu_deadline": swu_deadline,
            "swu_event_date": swu_event_date,
            "effective_deadline": effective_deadline,
            "confidence": confidence,
            "official_checked_at": official_checked_at,
            "swu_notices": swu_list,
        }
        sort_key = (
            STATUS_PRIORITY.get(status, 9),
            0 if future_deadlines else 1,
            min(pair[0] for pair in future_deadlines).timestamp() if future_deadlines else 0.0,
            0 if future_events else 1,
            min(pair[0] for pair in future_events).timestamp() if future_events else 0.0,
            onset[0] if onset is not None else 12,
            -_swu_notice_tier(swu_list),
            _authority_rank(comp["tags"]),
            catalog_index,
        )
        ranked_competitions.append((sort_key, entry))

    ranked_competitions.sort(key=lambda pair: pair[0])
    competitions = [entry for _, entry in ranked_competitions]

    return {
        "schema_version": 1,
        "generated_at": stamp,
        "disclaimer": DISCLAIMER,
        "stats": {
            "total_catalog": len(competitions),
            "open_or_upcoming": open_or_upcoming,
            "with_swu_notice": with_swu_notice,
            "upcoming_deadlines_30d": upcoming_deadlines_30d,
            "campus_extras": len(campus_extras),
        },
        "tracks": [dict(item) for item in TRACKS],
        "tags": [dict(item) for item in TAGS],
        "competitions": competitions,
        "campus_extras": campus_extras,
    }


def competitions_calendar(payload, *, instant=None):
    """Generate RFC 5545 VCALENDAR bytes for public competition deadlines and match dates."""
    current = (instant or now()).astimezone(SHANGHAI)
    stamp = current.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    cutoff_day = current.date() - timedelta(days=30)
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//MatchAll//SWU Notice Competitions//ZH",
        "CALSCALE:GREGORIAN",
    ]

    for comp in payload.get("competitions") or []:
        comp_id = comp["id"]
        name = _ical_text(comp["name"])
        public_swu_url = next(
            (n["url"] for n in (comp.get("swu_notices") or []) if not n.get("campus_only") and n.get("url")),
            None,
        )
        official_url = comp.get("source_url") or comp.get("official_url") or ""

        for field, uid_suffix, summary_prefix, target_url in (
            ("swu_deadline", "swu-ddl", "[西大报名截止] ", public_swu_url or official_url),
            ("registration_deadline", "reg-ddl", "[官网报名截止] ", official_url),
            ("competition_date", "event", "[比赛] ", official_url),
        ):
            parsed = _calendar_start(comp.get(field))
            if parsed is None or parsed[0] < cutoff_day:
                continue
            lines.extend(
                [
                    "BEGIN:VEVENT",
                    f"UID:comp-{comp_id}-{uid_suffix}@swu-notice",
                    f"DTSTAMP:{stamp}",
                    *parsed[1],
                    f"SUMMARY:{summary_prefix}{name}",
                    "CATEGORIES:学科竞赛",
                    f"URL:{target_url}",
                    "END:VEVENT",
                ]
            )

    for extra in payload.get("campus_extras") or []:
        if extra.get("campus_only"):
            continue
        notice_id = extra["id"]
        title = _ical_text(extra["title"])
        url = extra.get("url") or ""
        ddl = _calendar_start(extra.get("deadline"))
        evt = _calendar_start(extra.get("event_date"))
        if ddl is not None and ddl[0] < cutoff_day:
            ddl = None
        if evt is not None and evt[0] < cutoff_day:
            evt = None
        if ddl is not None and evt is not None and ddl[0] == evt[0]:
            evt = None
        if ddl is not None:
            lines.extend(
                [
                    "BEGIN:VEVENT",
                    f"UID:comp-extra-{notice_id}@swu-notice",
                    f"DTSTAMP:{stamp}",
                    *ddl[1],
                    f"SUMMARY:[校内竞赛截止] {title}",
                    "CATEGORIES:校内竞赛",
                    f"URL:{url}",
                    "END:VEVENT",
                ]
            )
        if evt is not None:
            uid = f"comp-extra-{notice_id}@swu-notice" if ddl is None else f"comp-extra-{notice_id}-event@swu-notice"
            lines.extend(
                [
                    "BEGIN:VEVENT",
                    f"UID:{uid}",
                    f"DTSTAMP:{stamp}",
                    *evt[1],
                    f"SUMMARY:[校内竞赛] {title}",
                    "CATEGORIES:校内竞赛",
                    f"URL:{url}",
                    "END:VEVENT",
                ]
            )

    lines.append("END:VCALENDAR")
    return ("\r\n".join(map(_fold_ical_line, lines)) + "\r\n").encode("utf-8")
