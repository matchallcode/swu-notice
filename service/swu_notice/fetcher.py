import json
import os
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from xml.etree import ElementTree

import httpx
from bs4 import BeautifulSoup, NavigableString
from soupsieve import SelectorSyntaxError

from .session_store import cookie_jar, cookie_rows


SHANGHAI = timezone(timedelta(hours=8))
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
ARTICLE_PATH = re.compile(r"/(?:info/\d+/\d+\.htm|content_tz\.jsp|cont\.jsp|wzc_nr\.jsp)$", re.I)
CAMPUS_PATH = re.compile(r"/(?:content_tz|cont)\.jsp$", re.I)
VSB_QUERY_KEYS = ("urltype", "wbtreeid", "wbnewsid", "wbcontentid", "wbnewsid2", "wbtreeid2")
VSB_ID_KEYS = frozenset(VSB_QUERY_KEYS[1:])
DETAIL_BODY_SELECTORS = '.v_news_content, #vsb_content, [id^="vsb_content_"], .aContent, article'
CAMPUS_HOSTS = {"ywtb.swu.edu.cn", "ehall.swu.edu.cn", "uaaap.swu.edu.cn"}
CAMPUS_TEXT = re.compile(r"发布范围\s*[:：]\s*校内可见|仅限校内")
CAS_HOST = "uaaap.swu.edu.cn"
DATE = re.compile(r"(?<!\d)(\d{4})[-./年](\d{1,2})[-./月](\d{1,2})(?!\d)")
MONTH_DAY_YEAR = re.compile(r"(\d{1,2})[-./](\d{1,2})(?:\s+|\s*/\s*)(\d{4})")
SPLIT_DATE = re.compile(r"(?<!\d)(?:(\d{2})(?:\s+|\s*[./]\s+)(\d{4})[-./](\d{2})|(\d{4})[-./](\d{2})\s+(\d{2}))(?!\d)")
DETAIL_DATE = re.compile(r"(?:发布时间|发布日期|发表时间|发布于)\s*[:：]?\s*" + DATE.pattern)
LIST_DATE_SELECTOR = (
    "time, .article-list-date, .list-time, .con_liebiao_cen_lb_cee_date, "
    ".con_bmgk_nero_lb_date, .jxzx_l, .date, .time, .timeer"
)
HEADER_DATE = re.compile(r"(?:^|\s)(?:日期|时间)\s*[:：]\s*" + DATE.pattern + r"日?(?=\s*(?:作者|编辑|点击|浏览|来源|$))")
SUBSECTION = re.compile(r"通知公告|公告通知|本科教学|学术动态|学科竞赛|创新创业|双创动态|竞赛通知")
TITLE_SELECTORS = (".jxzx_r h2", ".p1", ".title", "h3", ".h4", ".no-wrap", "h4", "h2", "p")
DETAIL_TITLE_SELECTORS = (
    'form[name="_newscontent_fromname"] h1', 'form[name="_newscontent_fromname"] h2',
    'form[name="_newscontent_fromname"] h3', '.wzxq_title', '.article-title',
    '.news-title', '.content-title', 'article h1', 'article h2', 'h1', 'h2',
)
STATIC_NAV_TITLES = {
    '学院简介', '学部简介', '研究院简介', '书院简介', '现任领导', '历任领导',
    '学院领导', '领导班子', '机构设置', '组织机构', '联系我们', '联系方式',
    '纪委信箱', '院长信箱', '书记信箱', '主任信箱', '校友专栏', '校友之家',
    '学科建设', '学科专业', '师资队伍', '成果转化', '人才引进', '常用电话',
    'English', '한국어', '日本語',
}
NOISE_CHARS = re.compile(r"[\d\s./:\[\]()（）·•|_-]+")
NOISE_YEAR_MONTH_DAY = re.compile(
    r"[\[\]()（）【】\s]*(?:19|20)\d{2}\s*[-./年]\s*\d{1,2}(?:\s*[-./月]\s*\d{1,2}\s*日?|\s*月)?[\[\]()（）【】\s]*"
)
NOISE_MONTH_DAY = re.compile(r"[\[\]()（）【】\s]*\d{1,2}\s*[月./-]\s*\d{1,2}\s*日?[\[\]()（）【】\s]*")
NOISE_DAY_MONTH = re.compile(r"[\[\]()（）【】\s]*\d{1,2}\s*[月日][\[\]()（）【】\s]*")
NOISE_CTA = {
    "详情", "查看详情", "查看详细", "更多", "阅读全文", "点击查看",
    "more", "detail", "details", "new", "hot", "top", "置顶",
}
TRAILING_ELLIPSIS = re.compile(
    r"(?:\.{3,}|…+|·{3,})(?:\s*[\[【(（][^\[\]【】()（）]{1,16}[\]】)）])?\s*$"
)
MIDWORD_ELLIPSIS = re.compile(
    r"[0-9A-Za-z\u4e00-\u9fff](?:\.{3,}|…+)[0-9A-Za-z\u4e00-\u9fff]"
)
MISSING_PAGE_TITLE = re.compile(
    r"(?:(?:该|此)?(?:通知|文章|信息|页面|新闻|内容|资源|网页|链接)\s*(?:已删除|已被删除|不存在|未找到|已失效))|"
    r"^(?:信息|页面|文章|通知)?\s*(?:不存在|已删除|未找到|404)\s*$|"
    r"无法找到该?页|找不到(?:该|此)?页面|\b404\b(?:\s*not\s*found)?|page\s*not\s*found|^not\s*found$",
    re.I,
)
MISSING_PAGE_BODY = re.compile(
    r"(?:该|此)?(?:文章|通知|信息|新闻|内容|页面|链接)\s*(?:不存在|已删除|已被删除|已下线|未找到|已失效)|"
    r"您访问的(?:页面|网页|内容|信息|文章)(?:不存在|已删除|无法访问|未找到)|"
    r"很抱歉[，,]?\s*(?:您)?(?:访问|查看)的(?:页面|网页|内容|信息|文章)不存在|"
    r"404\s*(?:Not\s*Found|错误)|HTTP\s*Status\s*404|Error\s*404",
    re.I,
)
GENERIC_SECTION_TITLES = {"通知公告", "公告通知", "新闻动态", "学院新闻", "工作通知", "活动预告", "系统提示", "提示信息"}
NAV_CHROME = re.compile(r"(?:nav|menu|header|footer|crumb|breadcrumb|friendlink|quicklink)", re.I)
CHROME_HEADER_IGNORE = re.compile(r"\b(?:article|news|content|detail|title|main|body)[_-]?header\b", re.I)
TITLE_SUFFIX = re.compile(
    r"\s*[-_|—]\s*(?:[^-_|—]*(?:学院|学部|研究院|书院|中心|处|部|委|室|馆|网|在线|基地|重点实验室)|"
    r"通知公告|公告通知|工作通知|活动预告|本科教学|学术动态|新闻动态|新闻网|首页|西南大学.*)$"
)
CIS_COLLEGE = "计算机与信息科学学院 / 软件学院"
CIS_ACCOUNT = re.compile(r"计信|计算机与信息科学|软件学院")


class FetchError(Exception):
    pass


@dataclass
class FetchResult:
    source: dict
    records: list[dict]
    error: str | None = None


def canonical_url(url, base=""):
    try:
        raw_url = (url or "").strip()
        raw_base = (base or "").strip()
        parts = urlsplit(urljoin(raw_base, raw_url))
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
            return None
        netloc = parts.netloc.lower()
        if parts.port == (443 if parts.scheme == "https" else 80):
            netloc = netloc.rsplit(":", 1)[0]
        path = re.sub(r";jsessionid=[^/;?#]*", "", parts.path, flags=re.I) or "/"
        return urlunsplit((parts.scheme, netloc, path, parts.query, ""))
    except ValueError:
        return None


def campus_url(url):
    parts = urlsplit(url)
    return parts.hostname in CAMPUS_HOSTS or bool(CAMPUS_PATH.search(parts.path))


def campus_source(source):
    return source.get("visibility") == "campus_only" or bool(source.get("campus_only") or source.get("session_name"))


def filter_vsb_query(query: str) -> list[tuple[str, str]]:
    """Keep only allowlisted VSB query parameters with expected value formats."""
    return [
        (key, value) for key, value in parse_qsl(query)
        if (key == "urltype" and re.fullmatch(r"news\.NewsContentUrl", value))
        or (key in VSB_ID_KEYS and re.fullmatch(r"\d{1,20}", value))
    ]


def public_campus_url(url, fallback=None):
    if fallback:
        official = canonical_url(fallback)
        if official:
            return urlunsplit(urlsplit(official)._replace(query="", fragment=""))
    cleaned = canonical_url(url) or (url or "").strip()
    parts = urlsplit(cleaned)
    host = (parts.hostname or "").lower()
    if parts.path.lower().endswith(".jsp") and (host == "swu.edu.cn" or host.endswith(".swu.edu.cn")):
        query = urlencode(filter_vsb_query(parts.query))
        return urlunsplit(parts._replace(query=query, fragment=""))
    return urlunsplit(parts._replace(query="", fragment=""))


def _publication_date(value):
    # Keep undated notices, but never sort an event in the future as a publication.
    return value if value and value[:10] <= datetime.now(SHANGHAI).date().isoformat() else None


def _iso_date(year, month, day):
    try:
        return _publication_date(date(int(year), int(month), int(day)).isoformat())
    except ValueError:
        return None


def parse_list_date(text):
    match = MONTH_DAY_YEAR.fullmatch(text)
    if match:
        month, day, year = match.groups()
        return _iso_date(year, month, day)
    match = DATE.search(text)
    if match:
        return _iso_date(*match.groups())
    match = SPLIT_DATE.search(text)
    if match:
        day, year, month, reverse_year, reverse_month, reverse_day = match.groups()
        return _iso_date(year or reverse_year, month or reverse_month, day or reverse_day)
    return None


def is_noise_title(text: str | None) -> bool:
    """Return True if a scraped title is empty, single-char, date/number/bullet noise, or generic CTA."""
    stripped = (text or "").strip()
    if len(stripped) <= 1:
        return True
    if (NOISE_CHARS.fullmatch(stripped) or NOISE_YEAR_MONTH_DAY.fullmatch(stripped)
            or NOISE_MONTH_DAY.fullmatch(stripped) or NOISE_DAY_MONTH.fullmatch(stripped)):
        return True
    cta = stripped.strip(" \t\r\n·•|_-[]()（）<>《》>+【】「」〔〕［］").casefold()
    return not cta or cta in NOISE_CTA


def is_truncated_title(title: str | None) -> bool:
    """Return True if a title appears truncated with trailing or mid-word ellipsis."""
    text = " ".join((title or "").split())
    if not text:
        return False
    return bool(TRAILING_ELLIPSIS.search(text) or MIDWORD_ELLIPSIS.search(text))


def _strip_ellipsis_tail(text: str) -> str:
    return TRAILING_ELLIPSIS.sub("", text).strip()


def prefer_full_title(current: str | None, candidate: str | None) -> str:
    """Choose the fuller non-noise, non-truncated title between current and candidate."""
    curr = " ".join((current or "").split())
    cand = " ".join((candidate or "").split())
    if not cand:
        return curr
    if not curr:
        return cand
    curr_noise = is_noise_title(curr)
    cand_noise = is_noise_title(cand)
    if cand_noise:
        return curr if not curr_noise else curr
    if curr_noise:
        return cand
    if cand in STATIC_NAV_TITLES and curr not in STATIC_NAV_TITLES:
        return curr
    curr_trunc = is_truncated_title(curr)
    cand_trunc = is_truncated_title(cand)
    if cand_trunc:
        if not curr_trunc:
            return curr
        return cand if len(_strip_ellipsis_tail(cand)) > len(_strip_ellipsis_tail(curr)) else curr
    if curr_trunc:
        return cand
    curr_compact = re.sub(r"\s+", "", curr)
    cand_compact = re.sub(r"\s+", "", cand)
    if cand_compact.startswith(curr_compact) and len(cand_compact) > len(curr_compact):
        return cand
    return curr


def _strip_title_suffix(text: str) -> str:
    for _ in range(3):
        stripped = TITLE_SUFFIX.sub("", text).strip()
        if stripped == text:
            break
        text = stripped
    return text


def _valid_detail_title(text: str) -> bool:
    return (
        len(text) >= 4
        and not is_noise_title(text)
        and text not in STATIC_NAV_TITLES
        and text not in GENERIC_SECTION_TITLES
        and not MISSING_PAGE_TITLE.search(text)
    )


def extract_detail_title(soup) -> str | None:
    """Extract the real article title from a VSB/college detail page."""
    for sel in DETAIL_TITLE_SELECTORS:
        for element in soup.select(sel):
            if _in_nav_chrome(element):
                continue
            text = " ".join(element.get_text(" ", strip=True).split())
            if _valid_detail_title(text):
                return text
    if soup.title:
        text = _strip_title_suffix(" ".join(soup.title.get_text(" ", strip=True).split()))
        if _valid_detail_title(text):
            return text
    return None


def _join_title_parts(parts: list[str]) -> str:
    if not parts:
        return ""
    out = parts[0]
    for part in parts[1:]:
        if out[-1].isascii() and out[-1].isalnum() and part[0].isascii() and part[0].isalnum():
            out += " " + part
        else:
            out += part
    return out


def _element_title(element) -> str:
    inner = " ".join(element.get_text(" ", strip=True).split())
    attr = " ".join((element.get("title") or "").split())
    if is_noise_title(inner):
        inner = ""
    if is_noise_title(attr):
        attr = ""
    return prefer_full_title(attr, inner)


def _title(node, link, selector):
    link_attr = " ".join((link.get("title") or "").split())
    if is_noise_title(link_attr):
        link_attr = ""
    if selector:
        for element in node.select(selector):
            cand = _element_title(element)
            if cand:
                return prefer_full_title(link_attr, cand)
    for sel in TITLE_SELECTORS:
        for element in link.select(sel):
            cand = _element_title(element)
            if cand:
                return prefer_full_title(link_attr, cand)
    candidates = [
        " ".join(text.split())
        for text in link.stripped_strings
        if text.strip() and not is_noise_title(text)
    ]
    return prefer_full_title(link_attr, _join_title_parts(candidates))


def _in_nav_chrome(link) -> bool:
    for parent in link.parents:
        if parent.name is None or parent.name == "[document]":
            break
        parent_id = parent.get("id") or ""
        if parent_id.startswith("line_u") or parent.name == "article" or (
            parent.name == "form" and parent.get("name") == "_newscontent_fromname"
        ):
            return False
        if parent.name in ("header", "nav", "footer"):
            return True
        classes = parent.get("class") or []
        if isinstance(classes, str):
            classes = [classes]
        attrs_text = " ".join([str(parent_id), *(str(item) for item in classes)])
        if NAV_CHROME.search(CHROME_HEADER_IGNORE.sub(" ", attrs_text)):
            return True
    return False


def _list_published_at(node, link, selector):
    # A shared wrapper may contain several unrelated articles and their dates.
    if not selector:
        node = link.find_parent(["li", "tr"]) or node
        if any(other["href"] != link["href"] for other in node.find_all("a", href=True)):
            node = link
    date_node = node.select_one(selector or LIST_DATE_SELECTOR)
    if date_node:
        return parse_list_date(date_node.get("datetime") or date_node.get_text(" ", strip=True))
    # Some VSB rows have only an unlabelled date next to the link. Never
    # search the combined title and preview for an arbitrary event date.
    candidates = node.find_all(string=True, recursive=False) + node.find_all(["div", "span", "p", "b", "em", "i"])
    for part in candidates:
        text = part.get_text(" ", strip=True)
        if (NOISE_YEAR_MONTH_DAY.fullmatch(text) or SPLIT_DATE.fullmatch(text)
                or MONTH_DAY_YEAR.fullmatch(text)):
            published = parse_list_date(text)
            if published:
                return published
    return None


def _list_item(node, base_url, selectors, link=None):
    selector = selectors.get("link") or selectors.get("title")
    if link is None:
        link = node.select_one(selector) if selector else node.select_one("a[href]")
    if link is not None and not link.get("href"):
        link = link.find("a", href=True) or link.find_parent("a", href=True)
    if link is None:
        return None
    url = canonical_url(link["href"], base_url)
    if not url or urlsplit(url).hostname != urlsplit(base_url).hostname:
        return None
    if not selectors and not ARTICLE_PATH.search(urlsplit(url).path):
        # Some VSB containers begin with a thumbnail or unrelated navigation link.
        for candidate in node.select("a[href]"):
            candidate_url = canonical_url(candidate["href"], base_url)
            if (candidate_url and urlsplit(candidate_url).hostname == urlsplit(base_url).hostname
                    and ARTICLE_PATH.search(urlsplit(candidate_url).path)):
                link, url = candidate, candidate_url
                break
        else:
            return None
    title = _title(node, link, selectors.get("title"))
    if not title:
        return None
    published_at = _list_published_at(node, link, selectors.get("date"))
    if not published_at and title.strip() in STATIC_NAV_TITLES:
        return None
    return {"url": url, "title": title, "published_at": published_at}


def _merge_list_record(notices: dict[str, dict], item: dict) -> None:
    """Merge a list item into notices, upgrading truncated/prefix titles and backfilling dates."""
    url = item["url"]
    existing = notices.get(url)
    if existing is None:
        notices[url] = item
        return
    existing["title"] = prefer_full_title(existing.get("title"), item.get("title"))
    if not existing.get("published_at") and item.get("published_at"):
        existing["published_at"] = item["published_at"]


def parse_vsb_list(soup, base_url, selectors=None):
    selectors = selectors or {}
    notices = {}
    if selectors.get("item"):
        candidates = soup.select(selectors["item"])
    else:
        candidates = soup.select('[id^="line_u"]')
    for node in candidates:
        item = _list_item(node, base_url, selectors)
        if item:
            _merge_list_record(notices, item)
    if not selectors:
        for link in soup.find_all("a", href=True):
            if _in_nav_chrome(link):
                continue
            url = canonical_url(link["href"], base_url)
            if not url or not ARTICLE_PATH.search(urlsplit(url).path):
                continue
            node = link.find_parent(["li", "div", "tr"]) or link
            item = _list_item(node, base_url, {}, link)
            if item:
                _merge_list_record(notices, item)
    return list(notices.values())


def _section_urls(soup, base_url):
    sections = {}
    more = {}
    for link in soup.find_all("a", href=True):
        labelled = SUBSECTION.search(link.get_text(strip=True))
        if not labelled and not link["href"].lower().endswith("tzgg.htm"):
            continue
        url = canonical_url(link["href"], base_url)
        if url and url != base_url and urlsplit(url).hostname == urlsplit(base_url).hostname:
            path = urlsplit(url).path
            if path.lower().endswith(".htm") and not ARTICLE_PATH.search(path):
                if labelled:
                    sections.setdefault(url, None)
                if path.lower().endswith("/tzgg.htm"):
                    # Some homepages put the heading outside the image-only "more" link.
                    more.setdefault(url, None)
    # Preserve the original three discoveries, then include additional notice
    # columns (up to seven on one faculty site) without expanding other topics.
    selected = dict.fromkeys(list(sections)[:3])
    return list(selected | more)[:8]


def _infer_wechat_college(account_name: str | None) -> str | None:
    if account_name and CIS_ACCOUNT.search(account_name):
        return CIS_COLLEGE
    return None


def _feed_date(value):
    if not value:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            ts = value / 1000 if value > 1e12 else value
            return datetime.fromtimestamp(ts, tz=SHANGHAI).date().isoformat()
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(value, str) and value.strip().isdigit():
        try:
            num = int(value.strip())
            ts = num / 1000 if num > 1e12 else num
            return datetime.fromtimestamp(ts, tz=SHANGHAI).date().isoformat()
        except (OSError, OverflowError, ValueError):
            return None
    try:
        text = str(value).strip()
        try:
            parsed = parsedate_to_datetime(text)
        except (ValueError, TypeError):
            parsed = datetime.fromisoformat(text)
        return parsed.astimezone(SHANGHAI).date().isoformat() if parsed.tzinfo else parsed.date().isoformat()
    except (ValueError, TypeError):
        return None


def _build_feed_record(raw_url, title, published_at, raw_body, feed_url, account_name=None):
    url = canonical_url(raw_url or "", feed_url)
    cleaned_title = (title or "").strip()
    host = urlsplit(url).hostname if url else ""
    if not cleaned_title or "." not in host or host == urlsplit(feed_url).hostname:
        return None
    body = BeautifulSoup(str(raw_body or ""), "html.parser").get_text(" ", strip=True)
    record = {
        "url": url,
        "title": cleaned_title,
        "published_at": _publication_date(published_at),
        "body_text": body[:3000],
        "campus_only": campus_url(url) or bool(CAMPUS_TEXT.search(body)),
        "detail_pending": False,
    }
    if account_name:
        record["account_name"] = account_name
    college = _infer_wechat_college(account_name)
    if college:
        record["college"] = college
    return record


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _xml_text(element) -> str:
    return "".join(element.itertext()).strip()


def _extract_json_account(item, fallback=None):
    if not isinstance(item, dict):
        return fallback
    for key in ("channel_name", "mp_name"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    author = item.get("author")
    if isinstance(author, dict) and isinstance(author.get("name"), str) and author["name"].strip():
        return author["name"].strip()
    if isinstance(author, str) and author.strip():
        return author.strip()
    authors = item.get("authors")
    if isinstance(authors, list) and authors:
        first = authors[0]
        if isinstance(first, dict) and isinstance(first.get("name"), str) and first["name"].strip():
            return first["name"].strip()
        if isinstance(first, str) and first.strip():
            return first.strip()
    return fallback


def parse_rss(content, feed_url):
    root = ElementTree.fromstring(content)
    if root.tag != "rss" or root.find("channel") is None:
        raise FetchError("响应不是 RSS 订阅源")
    notices = {}
    for item in root.findall("./channel/item"):
        account = None
        for tag in ("channel_name", "mp_name", "author", "{http://purl.org/dc/elements/1.1/}creator", "source"):
            val = (item.findtext(tag) or "").strip()
            if val:
                account = val
                break
        body_raw = item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or item.findtext("description") or ""
        record = _build_feed_record(
            item.findtext("link"), item.findtext("title"), _feed_date(item.findtext("pubDate")),
            body_raw, feed_url, account,
        )
        if record:
            notices.setdefault(record["url"], record)
    return list(notices.values())


def parse_atom(content, feed_url):
    """Parse an Atom 1.0 XML feed into normalized notice records."""
    root = ElementTree.fromstring(content)
    if _local_name(root.tag) != "feed":
        raise FetchError("响应不是 Atom 订阅源")
    feed_account = None
    for child in root:
        if _local_name(child.tag) == "author":
            name_el = next((sub for sub in child if _local_name(sub.tag) == "name"), None)
            val = _xml_text(name_el) if name_el is not None else _xml_text(child)
            if val:
                feed_account = val
                break
    notices = {}
    for entry in root:
        if _local_name(entry.tag) != "entry":
            continue
        link_url, title, published_at, body_raw, account = None, "", None, "", None
        for child in entry:
            name = _local_name(child.tag)
            if name == "link":
                rel = child.attrib.get("rel", "alternate")
                href = child.attrib.get("href") or _xml_text(child)
                if href and (link_url is None or rel == "alternate"):
                    link_url = href
            elif name == "id" and not link_url:
                candidate = _xml_text(child)
                if candidate.startswith(("http://", "https://")):
                    link_url = candidate
            elif name == "title" and not title:
                title = _xml_text(child)
            elif name == "published":
                published_at = _feed_date(_xml_text(child)) or published_at
            elif name == "updated" and published_at is None:
                published_at = _feed_date(_xml_text(child))
            elif name == "content":
                body_raw = _xml_text(child)
            elif name == "summary" and not body_raw:
                body_raw = _xml_text(child)
            elif name in ("channel_name", "mp_name"):
                val = _xml_text(child)
                if val:
                    account = val
            elif name == "author" and not account:
                name_el = next((sub for sub in child if _local_name(sub.tag) == "name"), None)
                val = _xml_text(name_el) if name_el is not None else _xml_text(child)
                if val:
                    account = val
            elif name == "source" and not account:
                title_el = next((sub for sub in child if _local_name(sub.tag) == "title"), None)
                val = _xml_text(title_el) if title_el is not None else _xml_text(child)
                if val:
                    account = val
        record = _build_feed_record(link_url, title, published_at, body_raw, feed_url, account or feed_account)
        if record:
            notices.setdefault(record["url"], record)
    return list(notices.values())


def parse_wemprss_json(content, feed_url):
    """Parse we-mp-rss JSON Feed (/feed/all.json) into normalized notice records."""
    try:
        data = json.loads(content)
    except (ValueError, TypeError) as exc:
        raise FetchError("响应不是有效的 JSON 订阅源") from exc
    if isinstance(data, list):
        items, feed_account = data, None
    elif isinstance(data, dict):
        if data.get("error"):
            raise FetchError(str(data["error"]))
        feed_account = _extract_json_account(data)
        if isinstance(data.get("items"), list):
            items = data["items"]
        elif isinstance(data.get("data"), list):
            items = data["data"]
        elif isinstance(data.get("data"), dict) and isinstance(data["data"].get("items"), list):
            items = data["data"]["items"]
        elif isinstance(data.get("feeds"), list):
            items = data["feeds"]
        else:
            raise FetchError("响应不是有效的 JSON 订阅源")
    else:
        raise FetchError("响应不是有效的 JSON 订阅源")
    notices = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_url = item.get("url") or item.get("link") or (
            item.get("id") if str(item.get("id") or "").startswith(("http://", "https://")) else ""
        )
        date_val = (
            item.get("date_published") or item.get("pubDate") or item.get("published")
            or item.get("publish_time") or item.get("created_at") or item.get("updated")
        )
        body_raw = (
            item.get("content_html") or item.get("content_text") or item.get("content")
            or item.get("summary") or item.get("description") or ""
        )
        account = _extract_json_account(item, fallback=feed_account)
        record = _build_feed_record(raw_url, str(item.get("title") or ""), _feed_date(date_val), body_raw, feed_url, account)
        if record:
            notices.setdefault(record["url"], record)
    return list(notices.values())


def parse_feed(content, feed_url):
    """Auto-dispatch JSON, Atom, or RSS feed payload."""
    text = content.decode("utf-8", errors="replace") if isinstance(content, (bytes, bytearray)) else str(content)
    stripped = text.lstrip()
    if stripped.startswith(("{", "[")):
        return parse_wemprss_json(text, feed_url)
    root = ElementTree.fromstring(content)
    tag = _local_name(root.tag)
    if tag == "feed":
        return parse_atom(content, feed_url)
    if tag == "rss":
        return parse_rss(content, feed_url)
    raise FetchError("响应不是支持的订阅源格式")


def is_cas(url):
    parts = urlsplit(str(url))
    return parts.hostname == CAS_HOST


def response_url(response) -> str:
    try:
        return str(response.url)
    except RuntimeError:
        return ""


def redirected_to(response):
    location = response.headers.get("location") if response.is_redirect else None
    base_url = response_url(response)
    return urljoin(base_url, location) if location else base_url


def response_error(response):
    return f"HTTP {response.status_code}"


def _extract_detail_element(soup, body_selector=None):
    selector = body_selector or DETAIL_BODY_SELECTORS
    matches = soup.select(selector)
    for element in matches:
        if element.get_text(" ", strip=True):
            return element
    return matches[0] if matches else None


def extract_detail_published_at(soup, body_selector=None):
    """Read publication metadata before the article body, excluding quoted notices."""
    container = soup.select_one('form[name="_newscontent_fromname"]') or soup
    body = container.select_one(body_selector or DETAIL_BODY_SELECTORS)
    header = []
    for element in container.descendants:
        if element is body:
            break
        if type(element) is NavigableString:
            header.append(element.strip())
    text = " ".join(header).strip()
    match = DETAIL_DATE.search(text) or HEADER_DATE.search(text)
    if match:
        return _iso_date(*match.groups())
    date_node = soup.select_one(
        '.wzxq_title2, time[itemprop="datePublished"], .nr .bt > ul > li:first-child, '
        '.con_doc_cen_title_info > span:first-of-type, .article-datas'
    )
    if date_node and not any(parent is body for parent in date_node.parents):
        return parse_list_date(date_node.get("datetime") or date_node.get_text(" ", strip=True))
    return None


def _has_chrome_markup(soup) -> bool:
    if soup.find(["header", "nav", "footer"]) is not None:
        return True
    for tag in soup.find_all(True):
        tag_id = tag.get("id") or ""
        classes = tag.get("class") or []
        if isinstance(classes, str):
            classes = [classes]
        attrs_text = " ".join([str(tag_id), *(str(item) for item in classes)])
        if NAV_CHROME.search(CHROME_HEADER_IGNORE.sub(" ", attrs_text)):
            return True
    return False


MEDIA_TOKENS = ("/__local/", "showVsbpdfIframe", "showVsbVideo")


def _has_non_chrome_media(soup) -> bool:
    """Return True if the page contains non-navigation embedded media, PDFs, or VSB local assets."""
    for el in soup.select('iframe, embed, object, video, img[src*="/__local/"], a[href*="/__local/"]'):
        if not _in_nav_chrome(el):
            return True
    for node in soup.find_all(string=lambda s: bool(s) and any(tok in s for tok in MEDIA_TOKENS)):
        parent = getattr(node, "parent", None)
        if parent is None or not _in_nav_chrome(parent):
            return True
    return False


def is_auth_wall(response, soup=None, detail_text=None, body_selector=None) -> bool:
    """Return True if an HTTP 200/401/403 response is an auth/campus-access wall without article body."""
    resp_url = response_url(response)
    if is_cas(resp_url) or response.status_code in (401, 403):
        return True
    if response.status_code != 200:
        return False
    if soup is None:
        soup = BeautifulSoup(response.content, "html.parser")
    if detail_text is None:
        detail = _extract_detail_element(soup, body_selector)
        detail_text = detail.get_text(" ", strip=True) if detail else ""
    if detail_text:
        return False
    text = soup.get_text(" ", strip=True)
    return Fetcher._restricted_response(response) and (
        "统一身份认证" in text
        or "仅限校内访问" in text
        or "/auth/auth.htm" in urlsplit(resp_url).path.casefold()
    )


def is_missing_response(response, soup=None, body_selector=None) -> bool:
    """Return True if an HTTP response is a confirmed 404/410, soft-404, or empty VSB shell."""
    if is_cas(response_url(response)):
        return False
    if response.status_code in (404, 410):
        return True
    if response.status_code != 200:
        return False
    if soup is None:
        soup = BeautifulSoup(response.content, "html.parser")
    detail = _extract_detail_element(soup, body_selector)
    detail_text = detail.get_text(" ", strip=True) if detail else ""
    text = soup.get_text(" ", strip=True)
    if is_auth_wall(response, soup=soup, detail_text=detail_text, body_selector=body_selector):
        return False
    if len(detail_text) < 200:
        if soup.title:
            raw_title = " ".join(soup.title.get_text(" ", strip=True).split())
            stripped_title = _strip_title_suffix(raw_title)
            if MISSING_PAGE_TITLE.search(raw_title) or (stripped_title and MISSING_PAGE_TITLE.search(stripped_title)):
                return True
        for sel in ("h1", "h2", "h3", ".wzxq_title"):
            for element in soup.select(sel):
                if _in_nav_chrome(element):
                    continue
                heading = " ".join(element.get_text(" ", strip=True).split())
                if heading and MISSING_PAGE_TITLE.search(heading):
                    return True
        if MISSING_PAGE_BODY.search(detail_text or text):
            return True
    if (
        detail is None
        and soup.select_one('form[name="_newscontent_fromname"]') is None
        and soup.select_one("#js_content") is None
        and not _has_non_chrome_media(soup)
        and soup.find("html") is not None
        and soup.find("head") is not None
        and soup.title is not None
        and _has_chrome_markup(soup)
    ):
        return True
    return False


def _career_snapshot(source, known_urls):
    """Use a recent public listing from a secondary collector during origin outages."""
    if (source.get("id") != "swu-career" or source.get("url") != "https://swu.cqbys.com/"
            or campus_source(source) or not os.getenv("DATA_DIR")):
        return []
    path = Path(os.environ["DATA_DIR"]) / "career-list.html"
    try:
        stat = path.stat()
        if not 0 <= time.time() - stat.st_mtime <= 3600 or stat.st_size > 1_000_000:
            return []
        soup = BeautifulSoup(path.read_bytes(), "html.parser")
    except OSError:
        return []
    records = []
    for item in parse_vsb_list(soup, source["url"], source["selectors"]):
        url = item["url"]
        if (not re.fullmatch(r"https://swu[.]cqbys[.]com/news/view/aid/[0-9]+/tag/[a-z]+", url)
                or not item["published_at"] or known_urls.get(url)):
            continue
        item.update(metadata_only=url in known_urls, body_text="", campus_only=False,
                    detail_pending=False, missing=False)
        records.append(item)
    return records


class Fetcher:
    def __init__(self, proxy_url=None, session_store=None):
        self.proxy_url = proxy_url
        self.session_store = session_store
        self._hosts_lock = threading.Lock()
        self._host_locks = {}
        self._next_request = {}

    def _client(self, proxy=None, jar=None):
        return httpx.Client(
            proxy=proxy, cookies=jar, timeout=15, trust_env=False,
            headers={"User-Agent": USER_AGENT},
        )

    def _send(self, client, url):
        for _ in range(6):
            parts = urlsplit(url)
            host = parts.hostname
            with self._hosts_lock:
                lock = self._host_locks.setdefault(host, threading.Lock())
            with lock:
                delay = self._next_request.get(host, 0) - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                try:
                    request = client.build_request("GET", url)
                    # HTTPX merges cookies into a new default jar when building requests.
                    # Use the session jar itself so host-only and path rules remain intact.
                    request.headers.pop("cookie", None)
                    client.cookies.set_cookie_header(request)
                    response = client.send(request)
                finally:
                    self._next_request[host] = time.monotonic() + random.uniform(0.3, 0.8)
            target = redirected_to(response)
            if target == str(response.url):
                return response
            target = canonical_url(target)
            if not target:
                return response
            next_parts = urlsplit(target)
            if next_parts.netloc != parts.netloc or (parts.scheme == "https" and next_parts.scheme != "https"):
                # In particular, keep imported cookies on the configured host and leave CAS login to the user.
                return response
            url = target
        raise FetchError("重定向次数过多")

    def request(self, url, route="direct", session_name=None, on_response=None):
        if not canonical_url(url):
            raise FetchError("无效的 HTTP 地址")
        proxy = self.proxy_url if route == "atrust" else None
        if route == "atrust" and not proxy:
            raise FetchError("aTrust 代理未配置")
        try:
            if session_name:
                if self.session_store is None:
                    raise FetchError("未配置会话存储")
                if urlsplit(url).scheme != "https":
                    raise FetchError("会话请求需要 HTTPS")
                with self.session_store.edit(session_name) as state:
                    if state is None:
                        raise FetchError("会话 Cookie 尚未导入")
                    with self._client(proxy, cookie_jar(state["cookies"])) as client:
                        response = self._send(client, url)
                        state["cookies"] = cookie_rows(client.cookies.jar)
                        if on_response:
                            on_response(state, response)
                        return response
            with self._client(proxy, None) as client:
                return self._send(client, url)
        except (httpx.HTTPError, httpx.InvalidURL, OSError, ImportError, ValueError) as exc:
            raise FetchError(f"请求失败（{type(exc).__name__}）") from None

    def _list_request(self, url, source):
        route = source.get("proxy", "direct")
        session = source.get("session_name") if route != "auto" else None
        response = self.request(url, route, session)
        if response.status_code != 200 or is_cas(response.url):
            raise FetchError(response_error(response))
        return response

    def _detail(self, item, source, known_urls):
        url = item["url"]
        campus = campus_source(source) or campus_url(url) or bool(known_urls.get(url))
        item.update(campus_only=campus, detail_pending=False, body_text="", missing=False)
        if url in known_urls:
            item["metadata_only"] = True
        else:
            route = source.get("proxy", "direct")
            session = source.get("session_name")
            try:
                if route == "auto" and campus and self.proxy_url:
                    response = self.request(url, "atrust", session)
                else:
                    response = self.request(url, route, session if route != "auto" else None)
                campus |= self._restricted_response(response)
                if route == "auto" and campus and not item["campus_only"] and self.proxy_url:
                    response = self.request(url, "atrust", session)
                    campus |= self._restricted_response(response)
                if is_cas(response.url):
                    item["detail_pending"] = True
                elif response.status_code in (404, 410):
                    item["missing"] = True
                    item["detail_pending"] = False
                elif response.status_code == 200:
                    soup = BeautifulSoup(response.content, "html.parser")
                    body_selector = source.get("body_selector")
                    detail = _extract_detail_element(soup, body_selector)
                    detail_text = detail.get_text(" ", strip=True) if detail else ""
                    if is_auth_wall(response, soup=soup, detail_text=detail_text, body_selector=body_selector):
                        item["detail_pending"] = True
                    elif is_missing_response(response, soup=soup, body_selector=body_selector):
                        item["missing"] = True
                        item["detail_pending"] = False
                    else:
                        rescued = extract_detail_title(soup)
                        if rescued:
                            item["title"] = prefer_full_title(item.get("title"), rescued)
                        item["body_text"] = detail_text[:3000]
                        published = extract_detail_published_at(soup, body_selector)
                        item["published_at"] = published or item["published_at"]
                        if not item["published_at"]:
                            # An unlabelled time is weaker than a date from the list.
                            stamp = soup.select_one("time[datetime]")
                            if stamp and not any(parent is detail for parent in stamp.parents):
                                item["published_at"] = parse_list_date(stamp["datetime"])
                else:
                    item["detail_pending"] = True
            except FetchError:
                item["detail_pending"] = True
        item["campus_only"] = campus
        if campus or item["detail_pending"]:
            item["public_url"] = public_campus_url(url, source.get("public_url"))
        return item

    @staticmethod
    def _restricted_response(response):
        resp_url = response_url(response)
        if response.status_code in (401, 403) or is_cas(redirected_to(response)) or campus_url(resp_url):
            return True
        if response.status_code != 200:
            return False
        if "/auth/auth.htm" in urlsplit(resp_url).path.casefold():
            return True
        soup = BeautifulSoup(response.content, "html.parser")
        return bool(CAMPUS_TEXT.search(soup.get_text(" ", strip=True))) or bool(
            soup.title and "统一身份认证" in soup.title.get_text(strip=True)
        )

    def _fetch_wemprss(self, source):
        env_base = os.getenv("WEMPRSS_BASE_URL", "").strip().rstrip("/")
        if env_base:
            base = env_base
        else:
            parts = urlsplit(source["url"])
            base = f"{parts.scheme}://{parts.netloc}".rstrip("/")
        last_error = None
        for feed_url in (f"{base}/feed/all.json", f"{base}/feed/all.atom", f"{base}/feed/all.rss"):
            try:
                response = self._list_request(feed_url, source)
                return parse_feed(response.content, str(response.url))
            except (FetchError, ElementTree.ParseError, ValueError) as exc:
                last_error = str(exc) if isinstance(exc, FetchError) else type(exc).__name__
        raise FetchError(last_error or "公众号聚合订阅源不可用")

    def _fetch_source(self, source, known_urls):
        try:
            adapter = source.get("adapter")
            if adapter in ("rss", "wemprss"):
                if adapter == "wemprss":
                    records = self._fetch_wemprss(source)
                else:
                    response = self._list_request(source.get("list_url", source["url"]), source)
                    records = parse_rss(response.content, str(response.url))
                for record in records:
                    if campus_source(source) or record["campus_only"] or known_urls.get(record["url"]):
                        record["campus_only"] = True
                        record["public_url"] = public_campus_url(record["url"], source.get("public_url"))
                    if record["url"] in known_urls:
                        record["metadata_only"] = True
                return FetchResult(source, records)
            response = self._list_request(source.get("list_url", source["url"]), source)
            soup = BeautifulSoup(response.content, "html.parser")
            if soup.title and "统一身份认证" in soup.title.get_text(strip=True):
                raise FetchError("列表需要重新登录")
            base_url = str(response.url)
            records = {}
            for record in parse_vsb_list(soup, base_url, source.get("selectors")):
                _merge_list_record(records, record)
            if source.get("id") == "swu-career" and not records:
                raise FetchError("就业网公告列表为空")
            errors = []
            if source.get("discover_sections"):
                for section_url in _section_urls(soup, base_url):
                    try:
                        section = self._list_request(section_url, source)
                        for record in parse_vsb_list(BeautifulSoup(section.content, "html.parser"), str(section.url)):
                            _merge_list_record(records, record)
                    except FetchError as exc:
                        errors.append(str(exc))
            for record in records.values():
                self._detail(record, source, known_urls)
            return FetchResult(source, list(records.values()), "; ".join(errors) if errors else None)
        except (FetchError, SelectorSyntaxError, ElementTree.ParseError) as exc:
            error = str(exc) if isinstance(exc, FetchError) else type(exc).__name__
            if isinstance(exc, FetchError):
                backup = _career_snapshot(source, known_urls)
                if backup:
                    return FetchResult(source, backup)
            return FetchResult(source, [], error)

    def fetch_all(self, sources, known_urls=None):
        known_urls = known_urls or {}
        with ThreadPoolExecutor(max_workers=6) as executor:
            jobs = [executor.submit(self._fetch_source, source, known_urls)
                    for source in sources if source.get("enabled", True)]
            return [job.result() for job in jobs]
