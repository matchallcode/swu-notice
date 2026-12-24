import { deadlineTime, eventTime, getShanghaiParts, parseLocalDateTime } from './notice-dates';
import { canonicalCollege, hasProfile, matchNotice, parseAudienceProfile, type AudienceProfile } from './profile';
import { createProfileControls, matchesCollegeSearch } from './profile-controls';

type NoticeKind = 'upcoming' | 'publicity' | 'report';
type KindFilter = 'all' | NoticeKind;
type ViewMode = 'list' | 'calendar';
type CalendarTrack = 'deadline' | 'event';
type ScheduleFilter = 'all' | CalendarTrack;

type NoticeMetadata = {
  title: string;
  published_at?: string;
  source_name: string;
  source_type: string;
  college?: string;
  url: string;
};

type PublicNotice = NoticeMetadata & {
  campus_only: false;
  notice_kind: NoticeKind;
  category?: string;
  audience?: string;
  summary?: string;
  ai_summary?: boolean;
  deadline?: string;
  event_date?: string;
  audience_profile?: AudienceProfile;
};

type Notice = (NoticeMetadata & { campus_only: true }) | PublicNotice;

type Source = {
  college?: string;
  last_ok_at?: string;
};

type SourceType = 'all' | 'school' | 'college' | 'wechat' | 'campus';
type SortMode = 'latest' | 'deadline' | 'match';
type TimeDays = 0 | 7 | 30 | 90;

type FilterMask = {
  skipType?: boolean;
  skipKind?: boolean;
  skipCategory?: boolean;
  skipCollege?: boolean;
  skipDeadline?: boolean;
  skipAi?: boolean;
  skipRelated?: boolean;
};

type NoticeCalendarEvent = {
  kind: 'notice';
  notice: PublicNotice;
  track: CalendarTrack;
  ts: number;
  dateKey: string;
  monthKey: string;
  timeText: string;
  dateOnly: boolean;
  sortMinutes: number;
};

type CompetitionOverlayEvent = {
  kind: 'competition';
  title: string;
  shortTitle: string;
  badgeLabel: string;
  organizer?: string;
  summary?: string;
  url: string;
  track: CalendarTrack;
  ts: number;
  dateKey: string;
  monthKey: string;
  timeText: string;
  dateOnly: boolean;
  sortMinutes: number;
};

type CalendarEvent = NoticeCalendarEvent | CompetitionOverlayEvent;

const cisCollege = '计算机与信息科学学院 / 软件学院';
const pageSize = 40;
const dayMs = 24 * 60 * 60 * 1000;
const privateImTypes = ['dingtalk', 'feishu'];

const CATEGORY_ORDER = [
  '教务培养',
  '奖助评优',
  '学术科研',
  '招生就业',
  '学生活动',
  '党建思政',
  '校园生活',
  '行政人事',
  '其他',
] as const;

const KIND_LABELS: Record<NoticeKind, string> = {
  upcoming: '通知预告',
  publicity: '结果公示',
  report: '往期报道',
};

const WEEKDAY_SHORT = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'] as const;

const typeLabels: Record<SourceType, string> = {
  all: '全部',
  school: '学校官网',
  college: '学院官网',
  wechat: '微信公众号',
  campus: '校内限定',
};

const sourceBadgeVariants: Record<string, string> = {
  school: 'source-school',
  college: 'source-college',
  wechat: 'source-wechat',
  campus: 'source-campus',
};

const filters = document.querySelector<HTMLFormElement>('#filters')!;
const search = document.querySelector<HTMLInputElement>('#search')!;
const searchClear = document.querySelector<HTMLButtonElement>('#search-clear')!;
const searchHint = document.querySelector<HTMLElement>('#search-hint')!;
const timeButtons = [...document.querySelectorAll<HTMLButtonElement>('#time-range [data-days]')];
const sortButtons = [...document.querySelectorAll<HTMLButtonElement>('#sort-mode [data-sort]')];
const typeButtons = [...filters.querySelectorAll<HTMLButtonElement>('[data-type]')];
const kindFilterRow = document.querySelector<HTMLDivElement>('#kind-filter')!;
const kindButtons = [...kindFilterRow.querySelectorAll<HTMLButtonElement>('[data-kind]')];
const categoryRow = document.querySelector<HTMLDivElement>('#category-row')!;
const categoryChips = document.querySelector<HTMLDivElement>('#category-chips')!;
const cisFilter = document.querySelector<HTMLButtonElement>('#cis-filter')!;
const relatedOnlyBtn = document.querySelector<HTMLButtonElement>('#related-only-btn')!;
const relatedCount = document.querySelector<HTMLSpanElement>('#related-only-count')!;
const scheduleButtons = [...document.querySelectorAll<HTMLButtonElement>('[data-schedule]')];
const collegePicker = document.querySelector<HTMLDivElement>('#college-picker')!;
const collegeTrigger = document.querySelector<HTMLButtonElement>('#college-trigger')!;
const collegeTriggerLabel = document.querySelector<HTMLSpanElement>('#college-trigger-label')!;
const collegeMenu = document.querySelector<HTMLDivElement>('#college-menu')!;
const collegeSearch = document.querySelector<HTMLInputElement>('#college-search')!;
const collegeOptions = document.querySelector<HTMLDivElement>('#college-options')!;
const hasDeadlineBtn = document.querySelector<HTMLButtonElement>('#has-deadline-btn')!;
const hasDeadlineCount = document.querySelector<HTMLSpanElement>('#has-deadline-count')!;
const aiOnlyBtn = document.querySelector<HTMLButtonElement>('#ai-only-btn')!;
const aiOnlyCount = document.querySelector<HTMLSpanElement>('#ai-only-count')!;
const activeFiltersBar = document.querySelector<HTMLDivElement>('#active-filters')!;
const activeChips = document.querySelector<HTMLDivElement>('#active-chips')!;
const clearFilters = document.querySelector<HTMLButtonElement>('#clear-filters')!;

const statPublic = document.querySelector<HTMLElement>('#stat-public')!;
const statWeek = document.querySelector<HTMLElement>('#stat-week')!;
const statDdl = document.querySelector<HTMLButtonElement>('#stat-ddl')!;
const statDdlValue = document.querySelector<HTMLElement>('#stat-ddl-value')!;
const heroCalendarBtn = document.querySelector<HTMLButtonElement>('#hero-calendar-btn')!;
const statCampus = document.querySelector<HTMLButtonElement>('#stat-campus')!;
const statCampusValue = document.querySelector<HTMLElement>('#stat-campus-value')!;

const ddlStrip = document.querySelector<HTMLElement>('#ddl-strip')!;
const ddlStripNote = document.querySelector<HTMLSpanElement>('#ddl-strip-note')!;
const ddlList = document.querySelector<HTMLDivElement>('#ddl-list')!;
const ddlStripFooter = document.querySelector<HTMLDivElement>('#ddl-strip-footer')!;
const ddlStripToggle = document.querySelector<HTMLButtonElement>('#ddl-strip-toggle')!;
const ddlStripCalBtn = document.querySelector<HTMLButtonElement>('#ddl-strip-cal-btn')!;

const headerCalendarBtn = document.querySelector<HTMLButtonElement>('#header-calendar-btn')!;
const noticesSection = document.querySelector<HTMLElement>('#notices')!;
const resultsHeading = document.querySelector<HTMLHeadingElement>('#results-heading')!;
const noticesList = document.querySelector<HTMLUListElement>('#notice-list')!;
const resultsFooter = document.querySelector<HTMLDivElement>('#results-footer')!;
const message = document.querySelector<HTMLParagraphElement>('#list-message')!;
const sourceStatus = document.querySelector<HTMLElement>('#source-status')!;
const retryLoad = document.querySelector<HTMLButtonElement>('#retry-load')!;
const showMore = document.querySelector<HTMLButtonElement>('#show-more')!;

const viewSwitcher = document.querySelector<HTMLDivElement>('#view-switcher')!;
const viewButtons = [...viewSwitcher.querySelectorAll<HTMLButtonElement>('[data-view]')];
const calendarViewCount = document.querySelector<HTMLSpanElement>('#calendar-view-count')!;
const calendarPanel = document.querySelector<HTMLDivElement>('#calendar-panel')!;
const calPrev = document.querySelector<HTMLButtonElement>('#cal-prev')!;
const calNext = document.querySelector<HTMLButtonElement>('#cal-next')!;
const calToday = document.querySelector<HTMLButtonElement>('#cal-today')!;
const calMonthTitle = document.querySelector<HTMLHeadingElement>('#cal-month-title')!;
const calMonthSummary = document.querySelector<HTMLSpanElement>('#cal-month-summary')!;
const calGrid = document.querySelector<HTMLDivElement>('#cal-grid')!;
const calDayDetail = document.querySelector<HTMLElement>('#calendar-day-detail')!;
const calMonthList = document.querySelector<HTMLElement>('#calendar-month-list')!;
const calCompOverlayBtn = document.querySelector<HTMLButtonElement>('#cal-comp-overlay-btn')!;
const calCompOverlayLabel = document.querySelector<HTMLSpanElement>('#cal-comp-overlay-label')!;
const calCompOverlayCount = document.querySelector<HTMLSpanElement>('#cal-comp-overlay-count')!;
const calLegendComp = document.querySelector<HTMLElement>('#cal-legend-comp')!;

const themeButton = document.querySelector<HTMLButtonElement>('#theme-button')!;
const moonIcon = themeButton.querySelector<HTMLElement>('[data-theme-icon="moon"]')!;
const sunIcon = themeButton.querySelector<HTMLElement>('[data-theme-icon="sun"]')!;

const colorPreference = matchMedia('(prefers-color-scheme: dark)');
const updateFormat = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai',
  year: 'numeric',
  month: 'long',
  day: 'numeric',
  hour: '2-digit',
  minute: '2-digit',
});
let notices: Notice[] = [];
let filtered: Notice[] = [];
let allColleges: string[] = [];
let allCategories: string[] = [];
let hasAiSummaries = false;

let sourceType: SourceType = 'all';
let selectedKind: KindFilter = 'all';
let timeDays: TimeDays = 0;
let sortMode: SortMode = 'latest';
let selectedCollege = '';
let selectedCategory = '';
let hasDeadlineOnly = false;
let aiOnly = false;
let relatedOnly = false;
let scheduleFilter: ScheduleFilter = 'all';
const profileMatches = new Map<PublicNotice, ReturnType<typeof matchNotice>>();

let viewMode: ViewMode = 'list';
let calendarMonth = getShanghaiParts(Date.now()).ym;
let selectedCalDate = '';
let ddlStripExpanded = false;
let compOverlayEnabled = false;
let compOverlayLoading = false;
let compOverlayLoaded = false;
let compOverlayEvents: CompetitionOverlayEvent[] = [];

let displayed = 0;
let loading = true;

const profileControls = createProfileControls(CATEGORY_ORDER, cisCollege, (profile) => {
  if (!hasProfile(profile)) {
    relatedOnly = false;
    if (sortMode === 'match') selectSortMode('latest');
  }
  applyFilters();
}, () => {
  selectSortMode('match');
  applyFilters();
});

function text(record: Record<string, unknown>, key: string): string | undefined {
  const value = record[key];
  return typeof value === 'string' ? value.trim() || undefined : undefined;
}

function officialUrl(value: string | undefined): string | undefined {
  if (!value) return;
  try {
    const url = new URL(value);
    if ((url.protocol === 'https:' || url.protocol === 'http:') && !url.username && !url.password) {
      return url.href;
    }
  } catch {
    // A malformed URL is not safe to turn into a link.
  }
}

function parseNotice(record: Record<string, unknown>): Notice | undefined {
  const title = text(record, 'title');
  const source_name = text(record, 'source_name');
  const source_type = text(record, 'source_type');
  const visibility = record.visibility;
  if (privateImTypes.includes(source_type ?? '')
      || (visibility !== undefined && visibility !== 'public' && visibility !== 'campus_only')) return;
  const url = officialUrl(text(record, 'url'));
  if (!title || !source_name || !source_type || !url) return;
  const metadata = {
    title,
    source_name,
    source_type,
    url,
    published_at: text(record, 'published_at'),
    college: canonicalCollege(text(record, 'college')),
  };
  // Read public-only fields exclusively for notices explicitly marked public.
  if (visibility === 'campus_only' || record.campus_only === true
      || (visibility === undefined && record.campus_only !== false)) {
    return { ...metadata, campus_only: true };
  }
  const rawKind = text(record, 'notice_kind');
  const notice_kind: NoticeKind =
    rawKind === 'publicity' || rawKind === 'report' || rawKind === 'upcoming'
      ? rawKind
      : 'upcoming';
  return {
    ...metadata,
    campus_only: false,
    notice_kind,
    category: text(record, 'category'),
    audience: text(record, 'audience'),
    summary: text(record, 'summary'),
    ai_summary: record.ai_summary === true ? true : undefined,
    deadline: text(record, 'deadline'),
    event_date: record.detail_pending === true || notice_kind === 'report' ? undefined : text(record, 'event_date'),
    audience_profile: record.detail_pending === true ? undefined : parseAudienceProfile(record.audience_profile),
  };
}

function parseSource(record: Record<string, unknown>): Source {
  return {
    college: canonicalCollege(text(record, 'college')),
    last_ok_at: text(record, 'last_ok_at'),
  };
}

async function requestRecords(url: string): Promise<Record<string, unknown>[]> {
  const response = await fetch(url, {
    headers: { Accept: 'application/json' },
    signal: AbortSignal.timeout(10_000),
  });
  if (!response.ok) throw new Error('Cannot load data');
  const payload: unknown = await response.json();
  if (!Array.isArray(payload)) throw new Error('Invalid data response');
  return payload.filter((value) => value && typeof value === 'object' && !Array.isArray(value));
}

async function loadRecords(name: 'notices' | 'sources') {
  try {
    return { records: await requestRecords('/data/' + name + '.json'), sample: false };
  } catch (error) {
    const isLocal = ['localhost', '127.0.0.1', '[::1]'].includes(window.location.hostname);
    if (!isLocal && !import.meta.env.DEV) throw error;
    return { records: await requestRecords('/data/' + name + '.sample.json'), sample: true };
  }
}

function extractCalendarEvent(notice: PublicNotice, track: CalendarTrack): NoticeCalendarEvent | undefined {
  const value = track === 'deadline' ? notice.deadline : notice.event_date;
  if (!value || notice.notice_kind === 'report') return undefined;
  const ts = track === 'deadline' ? deadlineTime(value) : eventTime(value);
  if (!Number.isFinite(ts)) return undefined;
  const trimmed = value.trim();
  const localMatch = trimmed.match(/^(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2})(?::\d{2})?)?$/);
  const sh = getShanghaiParts(ts);
  if (localMatch) {
    if (sh.ymd !== localMatch[1]) return undefined;
    const timeText = localMatch[2] ?? '';
    const sortMinutes = timeText
      ? Number(timeText.slice(0, 2)) * 60 + Number(timeText.slice(3, 5))
      : track === 'deadline' ? 24 * 60 : 0;
    return {
      kind: 'notice',
      notice,
      track,
      ts,
      dateKey: localMatch[1],
      monthKey: localMatch[1].slice(0, 7),
      timeText,
      dateOnly: !localMatch[2],
      sortMinutes,
    };
  }
  return {
    kind: 'notice',
    notice,
    track,
    ts,
    dateKey: sh.ymd,
    monthKey: sh.ym,
    timeText: sh.hm,
    dateOnly: false,
    sortMinutes: Number(sh.hm.slice(0, 2)) * 60 + Number(sh.hm.slice(3, 5)),
  };
}

function withinDays(publishedAt: string | undefined, days: number, now: number): boolean {
  const ts = parseLocalDateTime(publishedAt, 'T23:59:59+08:00');
  return Number.isFinite(ts) && now - ts <= days * dayMs;
}

function compareLatest(a: Notice, b: Notice): number {
  const hasA = Boolean(a.published_at);
  const hasB = Boolean(b.published_at);
  if (hasA !== hasB) return hasA ? -1 : 1;
  const normA = (a.published_at || '').replace(' ', 'T');
  const normB = (b.published_at || '').replace(' ', 'T');
  return normB.localeCompare(normA);
}

function compareDeadline(a: Notice, b: Notice, now: number): number {
  const dlA = a.campus_only ? NaN : deadlineTime(a.deadline);
  const dlB = b.campus_only ? NaN : deadlineTime(b.deadline);
  const tierA = !Number.isFinite(dlA) ? 2 : dlA > now ? 0 : 1;
  const tierB = !Number.isFinite(dlB) ? 2 : dlB > now ? 0 : 1;
  if (tierA !== tierB) return tierA - tierB;
  if (tierA === 0 && dlA !== dlB) return dlA - dlB;
  if (tierA === 1 && dlA !== dlB) return dlB - dlA;
  return compareLatest(a, b);
}

function categoryRank(label: string): number {
  const idx = (CATEGORY_ORDER as readonly string[]).indexOf(label);
  if (idx === -1) return CATEGORY_ORDER.length - 1;
  if (label === '其他') return CATEGORY_ORDER.length;
  return idx;
}

function noticeTag(label: string, variant?: string): HTMLSpanElement {
  const tag = document.createElement('span');
  tag.classList.add('notice-tag');
  if (variant) tag.classList.add(variant);
  tag.textContent = label;
  return tag;
}

function noticeSourceTag(notice: Notice): HTMLSpanElement {
  const type = notice.source_type;
  const channel = Object.hasOwn(sourceBadgeVariants, type) && Object.hasOwn(typeLabels, type)
    ? typeLabels[type as SourceType] : '';
  const label = channel && !notice.source_name.includes(channel)
    ? channel + ' · ' + notice.source_name : notice.source_name;
  const variant = Object.hasOwn(sourceBadgeVariants, type)
    ? sourceBadgeVariants[type] : notice.campus_only ? 'source-campus' : 'source-school';
  const tag = noticeTag(label, variant);
  tag.title = label;
  return tag;
}

function createKindTag(kind: NoticeKind): HTMLButtonElement {
  const label = KIND_LABELS[kind];
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = `notice-tag kind-tag kind-${kind}`;
  btn.textContent = label;
  btn.setAttribute('aria-label', '按性质筛选：' + label);
  btn.addEventListener('click', () => {
    selectKind(kind);
    applyFilters();
    kindFilterRow.querySelector<HTMLButtonElement>(`[data-kind="${kind}"]`)?.focus({ preventScroll: true });
  });
  return btn;
}

function createCategoryTag(category: string): HTMLButtonElement {
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'notice-tag category-tag';
  btn.textContent = category;
  btn.setAttribute('aria-label', '按分类筛选：' + category);
  btn.addEventListener('click', () => {
    selectedCategory = category;
    applyFilters();
    const chip = categoryChips.querySelector<HTMLButtonElement>(`[data-category="${CSS.escape(selectedCategory)}"]`);
    chip?.focus({ preventScroll: true });
  });
  return btn;
}

function createLockIcon(): SVGSVGElement {
  const svgNs = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(svgNs, 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('width', '12');
  svg.setAttribute('height', '12');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '2.2');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  svg.setAttribute('aria-hidden', 'true');

  const rect = document.createElementNS(svgNs, 'rect');
  rect.setAttribute('x', '4');
  rect.setAttribute('y', '11');
  rect.setAttribute('width', '16');
  rect.setAttribute('height', '10');
  rect.setAttribute('rx', '2');

  const path = document.createElementNS(svgNs, 'path');
  path.setAttribute('d', 'M8 11V7a4 4 0 0 1 8 0v4');

  svg.append(rect, path);
  return svg;
}

function formatCountdown(deadline: string, now: number) {
  const trimmed = deadline.trim();
  const ts = deadlineTime(trimmed);
  if (!Number.isFinite(ts)) {
    return { remaining: NaN, countdown: '已截止', urgent: false, expired: true };
  }
  if (/^\d{4}-\d{2}-\d{2}$/.test(trimmed)) {
    const todayYmd = getShanghaiParts(now).ymd;
    const diff = utcEpochDays(trimmed) - utcEpochDays(todayYmd);
    const expired = diff < 0;
    const urgent = diff >= 0 && diff <= 3;
    const countdown = expired ? '已截止'
      : diff === 0 ? '今天截止'
      : '剩 ' + diff + ' 天';
    return { remaining: ts - now, countdown, urgent, expired };
  }
  const remaining = ts - now;
  const hours = Math.ceil(remaining / 3_600_000);
  const expired = remaining <= 0;
  const urgent = !expired && remaining <= 3 * dayMs;
  const countdown = expired ? '已截止'
    : hours < 24 ? '剩 ' + hours + ' 小时'
    : '剩 ' + Math.ceil(remaining / dayMs) + ' 天';
  return { remaining, countdown, urgent, expired };
}

function applyCountdownToTag(tag: HTMLElement, raw: string, now: number): boolean {
  const { countdown, urgent, expired } = formatCountdown(raw, now);
  tag.textContent = tag.dataset.compact === 'true'
    ? countdown
    : '截止 ' + raw + ' · ' + countdown;
  tag.classList.toggle('deadline-urgent', urgent);
  tag.classList.toggle('deadline-expired', expired);
  return expired;
}

function updateCountdowns() {
  const now = Date.now();
  let hasNewlyExpired = false;
  for (const tag of document.querySelectorAll<HTMLElement>('[data-deadline]')) {
    const raw = tag.dataset.deadline;
    if (!raw) continue;
    const wasExpired = tag.classList.contains('deadline-expired');
    const expired = applyCountdownToTag(tag, raw, now);
    if (!wasExpired && expired) hasNewlyExpired = true;
  }
  for (const tag of document.querySelectorAll<HTMLElement>('[data-event-date]')) {
    const value = tag.dataset.eventDate;
    if (!value) continue;
    const ts = eventTime(value);
    if (!Number.isFinite(ts)) continue;
    updateActivityLabel(tag, value, ts, /^\d{4}-\d{2}-\d{2}$/.test(value), now);
  }
  if (hasNewlyExpired) renderDdlStrip(now);
}

function updateActivityLabel(tag: HTMLElement, value: string, timestamp: number, dateOnly: boolean, now: number) {
  const days = utcEpochDays(getShanghaiParts(timestamp).ymd) - utcEpochDays(getShanghaiParts(now).ymd);
  const timing = days < 0 || (!dateOnly && timestamp <= now) ? '已开始'
    : days === 0 ? '今天' : days + ' 天后';
  tag.textContent = '活动/面试 ' + value + ' · ' + timing;
}


function createDateCard(publishedAt?: string): HTMLElement {
  const match = publishedAt?.match(/^(\d{4})-(\d{2}-\d{2})/);
  if (publishedAt && match) {
    const card = document.createElement('time');
    card.className = 'notice-date-card';
    card.dateTime = publishedAt;

    const md = document.createElement('span');
    md.className = 'date-md';
    md.textContent = match[2];

    const year = document.createElement('span');
    year.className = 'date-year';
    year.textContent = match[1];

    card.append(md, year);
    return card;
  }

  if (publishedAt) {
    const card = document.createElement('time');
    card.className = 'notice-date-card';
    card.dateTime = publishedAt;
    const md = document.createElement('span');
    md.className = 'date-md';
    md.textContent = publishedAt.slice(0, 10);
    card.append(md);
    return card;
  }

  const card = document.createElement('div');
  card.className = 'notice-date-card is-missing';
  const missing = document.createElement('span');
  missing.className = 'notice-date-missing';
  missing.textContent = '日期未标';
  card.append(missing);
  return card;
}

function createNotice(notice: Notice, now = Date.now(), track?: CalendarTrack): HTMLLIElement {
  const item = document.createElement('li');
  item.className = 'notice';

  const dateCard = createDateCard(notice.published_at);
  const body = document.createElement('div');
  body.className = 'notice-body';

  const title = document.createElement('h3');
  title.className = 'notice-title';
  const link = document.createElement('a');
  link.href = notice.url;
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
  link.textContent = notice.title;
  const arrow = document.createElement('span');
  arrow.className = 'ext-arrow';
  arrow.setAttribute('aria-hidden', 'true');
  arrow.textContent = '↗';
  link.append(' ', arrow);
  title.append(link);
  body.append(title);

  if (!notice.campus_only && notice.summary) {
    const summary = document.createElement('p');
    summary.className = notice.ai_summary ? 'notice-summary is-ai' : 'notice-summary';
    if (notice.ai_summary) {
      const badge = document.createElement('span');
      badge.className = 'ai-badge';
      badge.textContent = 'AI 摘要';
      summary.append(badge, ' ');
    }
    const summaryText = document.createElement('span');
    summaryText.textContent = notice.summary;
    summary.append(summaryText);
    body.append(summary);
  }

  const meta = document.createElement('div');
  meta.className = 'notice-meta';
  meta.append(noticeSourceTag(notice));

  if (notice.college && notice.college !== notice.source_name) {
    const collegeTag = document.createElement('button');
    collegeTag.type = 'button';
    collegeTag.className = 'notice-tag college-tag';
    collegeTag.textContent = notice.college;
    collegeTag.setAttribute('aria-label', '按学院筛选：' + notice.college);
    collegeTag.addEventListener('click', () => {
      selectedCollege = notice.college || '';
      applyFilters();
      collegeTrigger.focus({ preventScroll: true });
    });
    meta.append(collegeTag);
  }

  if (notice.campus_only) {
    const campusTag = document.createElement('span');
    campusTag.className = 'notice-tag campus-tag';
    const campusText = document.createElement('span');
    campusText.textContent = '校内限定 · 需校园网/VPN';
    campusTag.append(createLockIcon(), campusText);
    meta.append(campusTag);
  } else {
    meta.append(createKindTag(notice.notice_kind));
    if (notice.category) {
      meta.append(createCategoryTag(notice.category));
    }
    if (track !== 'event' && notice.deadline && Number.isFinite(deadlineTime(notice.deadline))) {
      const deadline = noticeTag('', 'notice-deadline');
      deadline.dataset.deadline = notice.deadline;
      applyCountdownToTag(deadline, notice.deadline, now);
      meta.append(deadline);
    }
    if (track !== 'deadline' && notice.event_date) {
      const activity = extractCalendarEvent(notice, 'event');
      const deadline = extractCalendarEvent(notice, 'deadline');
      if (activity && activity.dateKey !== deadline?.dateKey) {
        const tag = noticeTag('', 'notice-activity');
        tag.dataset.eventDate = notice.event_date;
        updateActivityLabel(tag, notice.event_date, activity.ts, activity.dateOnly, now);
        meta.append(tag);
      }
    }
    const match = profileMatches.get(notice);
    if (match) {
      const labels = { high: '高度匹配', medium: '值得关注', conditional: '可能相关', low: '其他群体' };
      const badge = noticeTag(labels[match.level] + ' · ' + match.reason, 'match-' + match.level);
      meta.append(badge);
      item.classList.toggle('is-match-low', match.level === 'low');
    }
  }

  body.append(meta);
  item.append(dateCard, body);
  return item;
}

function appendPage() {
  const now = Date.now();
  const page = filtered.slice(displayed, displayed + pageSize);
  noticesList.append(...page.map((notice) => createNotice(notice, now)));
  displayed += page.length;
  const remaining = filtered.length - displayed;
  showMore.hidden = remaining <= 0;
  resultsFooter.hidden = remaining <= 0;
  if (remaining > 0) {
    showMore.textContent = `显示更多（还有 ${remaining} 条）`;
  }
  updateCountdowns();
}

function matchesSearch(notice: Notice, terms: string[]): boolean {
  if (terms.length === 0) return true;
  const searchable = [notice.title, notice.source_name, notice.college];
  if (!notice.campus_only) {
    searchable.push(KIND_LABELS[notice.notice_kind], notice.category, notice.summary, notice.audience);
  }
  const haystack = searchable.join(' ').toLowerCase();
  return terms.every((term) => haystack.includes(term));
}

function isRelated(notice: Notice): boolean {
  const level = notice.campus_only ? undefined : profileMatches.get(notice)?.level;
  return level === 'high' || level === 'medium';
}

function matchesFilters(notice: Notice, terms: string[], now: number, mask: FilterMask = {}): boolean {
  if (!mask.skipType) {
    if (sourceType === 'campus' && !notice.campus_only) return false;
    if (sourceType !== 'campus' && sourceType !== 'all' && sourceType !== notice.source_type) return false;
  }
  if (!mask.skipKind && selectedKind !== 'all' && (notice.campus_only || notice.notice_kind !== selectedKind)) return false;
  if (timeDays > 0 && !withinDays(notice.published_at, timeDays, now)) return false;
  if (!mask.skipCollege && selectedCollege && notice.college !== selectedCollege) return false;
  if (!mask.skipCategory && selectedCategory && (notice.campus_only || notice.category !== selectedCategory)) return false;
  if (!mask.skipDeadline && hasDeadlineOnly && (notice.campus_only || !Number.isFinite(deadlineTime(notice.deadline)))) return false;
  if (!mask.skipAi && aiOnly && (notice.campus_only || notice.ai_summary !== true)) return false;
  if (!mask.skipRelated && relatedOnly && !isRelated(notice)) return false;
  return matchesSearch(notice, terms);
}

function renderDdlStrip(now: number) {
  const todayYmd = getShanghaiParts(now).ymd;
  const soon = notices
    .filter((notice): notice is PublicNotice => {
      if (notice.campus_only) return false;
      const dl = deadlineTime(notice.deadline);
      if (!Number.isFinite(dl)) return false;
      const raw = notice.deadline!.trim();
      if (/^\d{4}-\d{2}-\d{2}$/.test(raw)) {
        const diff = utcEpochDays(raw) - utcEpochDays(todayYmd);
        return diff >= 0 && diff <= 14;
      }
      return dl > now && dl - now <= 14 * dayMs;
    })
    .sort((a, b) => deadlineTime(a.deadline) - deadlineTime(b.deadline));

  statDdlValue.textContent = String(soon.length);
  ddlStrip.hidden = soon.length === 0;
  if (soon.length === 0) {
    ddlStripExpanded = false;
    ddlStripFooter.hidden = true;
    ddlStripToggle.hidden = true;
    ddlList.replaceChildren();
    return;
  }

  ddlStripNote.textContent = `共 ${soon.length} 项 · 仅统计公开通知 · 按截止时间升序`;
  const hasOverflow = soon.length > 6;
  if (!hasOverflow) ddlStripExpanded = false;
  ddlStripFooter.hidden = !hasOverflow;
  ddlStripToggle.hidden = !hasOverflow;
  if (hasOverflow) {
    ddlStripToggle.setAttribute('aria-expanded', String(ddlStripExpanded));
    ddlStripToggle.textContent = ddlStripExpanded ? '收起' : `展开全部 ${soon.length} 项`;
  }

  const visibleSoon = ddlStripExpanded || !hasOverflow ? soon : soon.slice(0, 6);
  const cards = visibleSoon.map((notice) => {
    const card = document.createElement('a');
    card.className = 'ddl-card';
    card.href = notice.url;
    card.target = '_blank';
    card.rel = 'noopener noreferrer';

    const head = document.createElement('span');
    head.className = 'ddl-card-head';
    head.append(noticeSourceTag(notice));

    const countdown = noticeTag('', 'notice-deadline');
    countdown.dataset.deadline = notice.deadline!;
    countdown.dataset.compact = 'true';
    countdown.title = '截止 ' + notice.deadline;
    applyCountdownToTag(countdown, notice.deadline!, now);
    head.append(countdown);

    const title = document.createElement('span');
    title.className = 'ddl-card-title';
    title.textContent = notice.title;
    title.title = notice.title;

    const foot = document.createElement('span');
    foot.className = 'ddl-card-foot';
    foot.textContent = '截止 ' + notice.deadline;

    if (notice.summary) {
      const summary = document.createElement('span');
      summary.className = notice.ai_summary ? 'ddl-card-summary is-ai' : 'ddl-card-summary';
      if (notice.ai_summary) {
        const badge = document.createElement('span');
        badge.className = 'ai-badge';
        badge.textContent = 'AI 摘要';
        summary.append(badge, ' ');
      }
      const summaryText = document.createElement('span');
      summaryText.textContent = notice.summary;
      summary.append(summaryText);
      card.append(head, title, summary, foot);
    } else {
      card.append(head, title, foot);
    }
    return card;
  });

  ddlList.replaceChildren(...cards);
}

function renderKpis(now: number) {
  let publicCount = 0;
  let campusCount = 0;
  let weekCount = 0;
  for (const notice of notices) {
    if (notice.campus_only) campusCount += 1;
    else publicCount += 1;
    if (withinDays(notice.published_at, 7, now)) weekCount += 1;
  }
  statPublic.textContent = String(publicCount);
  statWeek.textContent = String(weekCount);
  statCampusValue.textContent = String(campusCount);
  renderDdlStrip(now);
}

function renderTypeCounts(terms: string[], now: number) {
  const counts: Record<SourceType, number> = {
    all: 0,
    school: 0,
    college: 0,
    wechat: 0,
    campus: 0,
  };
  for (const notice of notices) {
    if (!matchesFilters(notice, terms, now, { skipType: true })) continue;
    counts.all += 1;
    if (notice.campus_only) counts.campus += 1;
    if (notice.source_type === 'school') counts.school += 1;
    else if (notice.source_type === 'college') counts.college += 1;
    else if (notice.source_type === 'wechat') counts.wechat += 1;
  }
  for (const button of typeButtons) {
    const type = (button.dataset.type || 'all') as SourceType;
    const badge = button.querySelector<HTMLElement>('.tab-count');
    if (badge) badge.textContent = String(counts[type] ?? 0);
  }
}

function renderKindFilter(terms: string[], now: number) {
  if (sourceType === 'campus') {
    kindFilterRow.hidden = true;
    return;
  }
  kindFilterRow.hidden = false;

  const counts: Record<KindFilter, number> = {
    all: 0,
    upcoming: 0,
    publicity: 0,
    report: 0,
  };
  for (const notice of notices) {
    if (notice.campus_only || !matchesFilters(notice, terms, now, { skipKind: true })) continue;
    counts.all += 1;
    counts[notice.notice_kind] += 1;
  }
  for (const button of kindButtons) {
    const kind = (button.dataset.kind || 'all') as KindFilter;
    const pressed = selectedKind === kind;
    button.setAttribute('aria-pressed', String(pressed));
    const count = counts[kind] ?? 0;
    button.classList.toggle('is-empty', !pressed && count === 0 && kind !== 'all');
    const badge = button.querySelector<HTMLElement>('.chip-count');
    if (badge) badge.textContent = String(count);
  }
}

function renderCategoryChips(terms: string[], now: number) {
  if (sourceType === 'campus' || (allCategories.length === 0 && !selectedCategory)) {
    categoryRow.hidden = true;
    categoryChips.hidden = true;
    categoryChips.replaceChildren();
    return;
  }

  const categoryCounts = new Map<string, number>();
  let totalPublic = 0;
  for (const notice of notices) {
    if (notice.campus_only || !matchesFilters(notice, terms, now, { skipCategory: true })) continue;
    totalPublic += 1;
    if (notice.category) {
      categoryCounts.set(notice.category, (categoryCounts.get(notice.category) ?? 0) + 1);
    }
  }

  const ordered = [...allCategories];
  if (selectedCategory && !ordered.includes(selectedCategory)) {
    ordered.push(selectedCategory);
    ordered.sort((a, b) => (categoryRank(a) - categoryRank(b)) || a.localeCompare(b, 'zh-CN'));
  }

  const buttons: HTMLButtonElement[] = [];
  const makeChip = (value: string, label: string, count: number) => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'category-chip';
    if (value) btn.dataset.category = value;
    const pressed = selectedCategory === value;
    btn.setAttribute('aria-pressed', String(pressed));
    if (!pressed && count === 0) btn.classList.add('is-empty');

    const textSpan = document.createElement('span');
    textSpan.textContent = label;
    const countSpan = document.createElement('span');
    countSpan.className = 'chip-count';
    countSpan.textContent = String(count);

    btn.append(textSpan, countSpan);
    btn.addEventListener('click', () => {
      selectedCategory = selectedCategory === value ? '' : value;
      applyFilters();
    });
    return btn;
  };

  buttons.push(makeChip('', '全部分类', totalPublic));
  for (const cat of ordered) {
    buttons.push(makeChip(cat, cat, categoryCounts.get(cat) ?? 0));
  }

  categoryRow.hidden = false;
  categoryChips.hidden = false;
  categoryChips.replaceChildren(...buttons);
}

function renderCollegeOptions() {
  const query = search.value.trim().toLowerCase();
  const terms = query ? query.split(/\s+/) : [];
  const now = Date.now();
  const collegeSearchTerm = collegeSearch.value.trim().toLowerCase();

  const counts = new Map<string, number>();
  let totalWithAnyCollege = 0;
  for (const notice of notices) {
    if (!matchesFilters(notice, terms, now, { skipCollege: true })) continue;
    if (notice.college) {
      totalWithAnyCollege += 1;
      counts.set(notice.college, (counts.get(notice.college) ?? 0) + 1);
    }
  }

  const list = [...allColleges];
  if (selectedCollege && !list.includes(selectedCollege)) {
    list.push(selectedCollege);
  }

  const matchingColleges = collegeSearchTerm
    ? list.filter((name) => matchesCollegeSearch(name, collegeSearchTerm))
    : list;

  const nodes: HTMLElement[] = [];
  if (!collegeSearchTerm) {
    nodes.push(createCollegeOption('', '全部学院', totalWithAnyCollege));
  }
  for (const name of matchingColleges) {
    nodes.push(createCollegeOption(name, name, counts.get(name) ?? 0));
  }

  if (nodes.length === 0) {
    const empty = document.createElement('p');
    empty.className = 'college-empty';
    empty.textContent = '未找到匹配的学院';
    collegeOptions.replaceChildren(empty);
    return;
  }

  collegeOptions.replaceChildren(...nodes);
}

function createCollegeOption(value: string, label: string, count: number): HTMLButtonElement {
  const option = document.createElement('button');
  option.type = 'button';
  option.className = 'college-option';
  option.title = label;
  if (value === cisCollege) option.classList.add('is-pinned');
  option.setAttribute('role', 'option');
  const isSelected = selectedCollege === value;
  option.setAttribute('aria-selected', String(isSelected));

  const nameSpan = document.createElement('span');
  nameSpan.className = 'college-opt-name';
  nameSpan.textContent = label;

  const countSpan = document.createElement('span');
  countSpan.className = 'college-opt-count';
  countSpan.textContent = '· ' + count;

  option.append(nameSpan, countSpan);
  option.addEventListener('click', () => {
    selectedCollege = value;
    closeCollegeMenu(true);
    applyFilters();
  });
  return option;
}

function openCollegeMenu() {
  collegeMenu.hidden = false;
  collegeTrigger.setAttribute('aria-expanded', 'true');
  collegeSearch.value = '';
  renderCollegeOptions();
  collegeSearch.focus();
}

function closeCollegeMenu(restoreFocus = false) {
  if (collegeMenu.hidden) return;
  collegeMenu.hidden = true;
  collegeTrigger.setAttribute('aria-expanded', 'false');
  if (restoreFocus) collegeTrigger.focus();
}

function renderActionPills(terms: string[], now: number) {
  const profileCollege = profileControls.profile.college;
  cisFilter.textContent = profileCollege ? '我的学院（' + profileCollege + '）' : '计信学院 / 软件学院';
  cisFilter.setAttribute('aria-pressed', String(selectedCollege === (profileCollege ?? cisCollege)));
  relatedOnlyBtn.hidden = !hasProfile(profileControls.profile) || sourceType === 'campus';
  relatedOnlyBtn.setAttribute('aria-pressed', String(relatedOnly));
  relatedCount.textContent = String(profileMatches.size
    ? notices.filter((notice) => isRelated(notice) && matchesFilters(notice, terms, now, { skipRelated: true })).length
    : 0);
  const matchButton = sortButtons.find((button) => button.dataset.sort === 'match');
  if (matchButton) matchButton.hidden = !hasProfile(profileControls.profile);

  collegeTriggerLabel.textContent = selectedCollege
    ? selectedCollege
    : `按学院筛选 (全部 ${allColleges.length || 40} 院)`;
  collegeTrigger.classList.toggle('is-active', Boolean(selectedCollege));
  if (selectedCollege) collegeTrigger.title = selectedCollege;
  else collegeTrigger.removeAttribute('title');

  const isCampusOnly = sourceType === 'campus';
  hasDeadlineBtn.hidden = isCampusOnly;
  aiOnlyBtn.hidden = isCampusOnly || !hasAiSummaries;

  let ddlMatches = 0;
  let aiMatches = 0;
  if (!isCampusOnly) {
    for (const notice of notices) {
      if (notice.campus_only) continue;
      if (Number.isFinite(deadlineTime(notice.deadline)) && matchesFilters(notice, terms, now, { skipDeadline: true })) {
        ddlMatches += 1;
      }
      if (notice.ai_summary === true && matchesFilters(notice, terms, now, { skipAi: true })) {
        aiMatches += 1;
      }
    }
  }

  hasDeadlineCount.textContent = String(ddlMatches);
  hasDeadlineBtn.setAttribute('aria-pressed', String(hasDeadlineOnly));
  statDdl.setAttribute('aria-pressed', String(hasDeadlineOnly));
  statCampus.setAttribute('aria-pressed', String(isCampusOnly));

  aiOnlyCount.textContent = String(aiMatches);
  aiOnlyBtn.setAttribute('aria-pressed', String(aiOnly));
}

function renderActiveFilters(rawQuery: string) {
  const chips: { label: string; clear: () => void }[] = [];
  if (sourceType !== 'all') {
    chips.push({ label: '来源: ' + typeLabels[sourceType], clear: () => selectType('all') });
  }
  if (selectedKind !== 'all') {
    chips.push({ label: '性质: ' + KIND_LABELS[selectedKind], clear: () => selectKind('all') });
  }
  if (timeDays > 0) {
    chips.push({ label: `时间: 近 ${timeDays} 天`, clear: () => selectTimeRange(0) });
  }
  if (selectedCollege) {
    chips.push({ label: '学院: ' + selectedCollege, clear: () => { selectedCollege = ''; } });
  }
  if (selectedCategory) {
    chips.push({ label: '分类: ' + selectedCategory, clear: () => { selectedCategory = ''; } });
  }
  if (hasDeadlineOnly) {
    chips.push({ label: '仅看有截止', clear: () => { hasDeadlineOnly = false; } });
  }
  if (aiOnly) {
    chips.push({ label: '仅看 AI 摘要', clear: () => { aiOnly = false; } });
  }
  if (relatedOnly) {
    chips.push({ label: '仅看与我相关', clear: () => { relatedOnly = false; } });
  }
  if (viewMode === 'calendar' && scheduleFilter !== 'all') {
    chips.push({ label: scheduleFilter === 'event' ? '仅活动' : '仅截止', clear: () => selectSchedule('all') });
  }
  if (rawQuery) {
    chips.push({ label: `关键词: "${rawQuery}"`, clear: () => { search.value = ''; } });
  }

  const hasAny = chips.length > 0;
  activeFiltersBar.hidden = !hasAny;
  clearFilters.hidden = !hasAny;
  if (!hasAny) {
    activeChips.replaceChildren();
    return;
  }

  const nodes = chips.map(({ label, clear }) => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'active-chip';
    btn.setAttribute('aria-label', '移除筛选：' + label);

    const textSpan = document.createElement('span');
    textSpan.textContent = label;
    const closeSpan = document.createElement('span');
    closeSpan.className = 'chip-remove';
    closeSpan.setAttribute('aria-hidden', 'true');
    closeSpan.textContent = '×';

    btn.append(textSpan, closeSpan);
    btn.addEventListener('click', () => {
      clear();
      applyFilters();
    });
    return btn;
  });

  activeChips.replaceChildren(...nodes);
}

function updateSearchUi() {
  const hasText = search.value.length > 0;
  searchClear.hidden = !hasText;
  searchHint.hidden = hasText;
}

function parseYm(ym: string): { year: number; month: number } | undefined {
  const m = ym.match(/^(\d{4})-(0[1-9]|1[0-2])$/);
  if (!m) return undefined;
  const year = Number(m[1]);
  const month = Number(m[2]);
  if (year < 2020 || year > 2099) return undefined;
  return { year, month };
}

function shiftYm(ym: string, deltaMonths: number): string {
  const parsed = parseYm(ym);
  if (!parsed) return getShanghaiParts(Date.now()).ym;
  const d = new Date(Date.UTC(parsed.year, parsed.month - 1 + deltaMonths, 1));
  return `${d.getUTCFullYear()}-${String(d.getUTCMonth() + 1).padStart(2, '0')}`;
}

function formatUtcYmd(d: Date): string {
  return `${d.getUTCFullYear()}-${String(d.getUTCMonth() + 1).padStart(2, '0')}-${String(d.getUTCDate()).padStart(2, '0')}`;
}

function utcEpochDays(ymd: string): number {
  const [y, m, d] = ymd.split('-').map(Number);
  return Math.floor(Date.UTC(y, m - 1, d) / dayMs);
}

function formatMonthHeading(ym: string): string {
  const parsed = parseYm(ym);
  return parsed ? `${parsed.year}年 ${parsed.month}月` : ym;
}

function formatDateLabel(ymd: string, todayYmd: string) {
  const [y, m, d] = ymd.split('-').map(Number);
  const dt = new Date(Date.UTC(y, m - 1, d));
  const weekday = WEEKDAY_SHORT[dt.getUTCDay()];
  const diff = utcEpochDays(ymd) - utcEpochDays(todayYmd);
  let rel = '';
  let relClass = 'is-upcoming';
  if (diff === 0) {
    rel = '今天';
    relClass = 'is-today';
  } else if (diff > 0) {
    rel = `剩 ${diff} 天`;
    relClass = diff <= 3 ? 'is-urgent' : 'is-upcoming';
  } else {
    rel = `已过 ${Math.abs(diff)} 天`;
    relClass = 'is-expired';
  }
  return {
    text: `${m}月${d}日 ${weekday}`,
    fullText: `${y}年${m}月${d}日 ${weekday}`,
    rel,
    relClass,
  };
}

function scheduleCounts(events: CalendarEvent[]): string {
  const deadlines = events.filter((event) => event.track === 'deadline').length;
  const activities = events.length - deadlines;
  return [
    deadlines ? deadlines + ' 项截止' : '',
    activities ? activities + ' 项活动' : '',
  ].filter(Boolean).join(' · ') || '暂无日程';
}

function eventStatus(
  ev: CalendarEvent,
  now: number,
  todayYmd = getShanghaiParts(now).ymd,
): 'urgent' | 'upcoming' | 'expired' {
  if (ev.dateOnly) {
    const diff = utcEpochDays(ev.dateKey) - utcEpochDays(todayYmd);
    if (diff < 0) return 'expired';
    if (diff <= 3) return 'urgent';
    return 'upcoming';
  }
  const remaining = ev.ts - now;
  if (remaining <= 0) return 'expired';
  if (remaining <= 3 * dayMs) return 'urgent';
  return 'upcoming';
}

function defaultSelectedDateForMonth(ym: string, eventDates: string[], todayYmd: string): string {
  if (todayYmd.startsWith(ym + '-')) {
    if (eventDates.includes(todayYmd)) return todayYmd;
    const upcoming = eventDates.find((d) => d >= todayYmd);
    if (upcoming) return upcoming;
  }
  if (eventDates.length > 0) return eventDates[0];
  return todayYmd.startsWith(ym + '-') ? todayYmd : `${ym}-01`;
}

function createCompetitionOverlayNotice(ev: CompetitionOverlayEvent, now: number): HTMLLIElement {
  const item = document.createElement('li');
  item.className = 'notice is-competition-overlay';

  const dateCard = createDateCard(ev.dateKey);
  const body = document.createElement('div');
  body.className = 'notice-body';

  const title = document.createElement('h3');
  title.className = 'notice-title';
  const link = document.createElement('a');
  link.href = ev.url;
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
  link.textContent = ev.title;
  const arrow = document.createElement('span');
  arrow.className = 'ext-arrow';
  arrow.setAttribute('aria-hidden', 'true');
  arrow.textContent = '↗';
  link.append(' ', arrow);
  title.append(link);
  body.append(title);

  if (ev.summary) {
    const summary = document.createElement('p');
    summary.className = 'notice-summary';
    summary.textContent = ev.summary;
    body.append(summary);
  }

  const meta = document.createElement('div');
  meta.className = 'notice-meta';
  meta.append(noticeTag('学科竞赛', 'comp-cal-badge'));

  if (ev.track === 'deadline') {
    const rawDeadline = ev.timeText ? `${ev.dateKey} ${ev.timeText}` : ev.dateKey;
    const info = formatCountdown(rawDeadline, now);
    const dlTag = noticeTag(`${ev.badgeLabel} ${rawDeadline} · ${info.countdown}`, 'notice-deadline');
    dlTag.classList.toggle('deadline-urgent', info.urgent);
    dlTag.classList.toggle('deadline-expired', info.expired);
    meta.append(dlTag);
  } else {
    const rawDate = ev.timeText ? `${ev.dateKey} ${ev.timeText}` : ev.dateKey;
    meta.append(noticeTag(`${ev.badgeLabel} ${rawDate}`, 'notice-activity'));
  }

  if (ev.organizer) {
    meta.append(noticeTag(ev.organizer));
  }

  const hubLink = document.createElement('a');
  hubLink.className = 'comp-overlay-hub-link';
  hubLink.href = '/competitions/';
  hubLink.textContent = '在学科竞赛页查看 →';
  meta.append(hubLink);

  body.append(meta);
  item.append(dateCard, body);
  return item;
}

async function fetchCompetitionOverlayJson(): Promise<unknown> {
  const fetchOne = async (url: string) => {
    const response = await fetch(url, {
      headers: { Accept: 'application/json' },
      signal: AbortSignal.timeout(10_000),
    });
    if (!response.ok) throw new Error('Cannot load competitions');
    return response.json();
  };
  try {
    return await fetchOne('/data/competitions.json');
  } catch (error) {
    const isLocal = ['localhost', '127.0.0.1', '[::1]'].includes(window.location.hostname);
    if (!isLocal && !import.meta.env.DEV) throw error;
    return fetchOne('/data/competitions.sample.json');
  }
}

async function enableCompetitionOverlay() {
  if (compOverlayLoading) return;
  if (compOverlayLoaded) {
    compOverlayEnabled = true;
    updateCompetitionOverlayUi();
    applyFilters();
    return;
  }
  compOverlayLoading = true;
  calCompOverlayBtn.disabled = true;
  calCompOverlayLabel.textContent = '加载竞赛中…';
  try {
    const [raw, mod] = await Promise.all([
      fetchCompetitionOverlayJson(),
      import('./competitions'),
    ]);
    const parsed = mod.parseCompetitionsPayload(raw);
    const extracted = mod.extractCompetitionCalendarEvents(parsed.competitions, [], 'all');
    compOverlayEvents = extracted
      .map((ev): CompetitionOverlayEvent | undefined => {
        const safeUrl = officialUrl(ev.url);
        if (!safeUrl) return undefined;
        return {
          kind: 'competition',
          title: ev.title,
          shortTitle: ev.shortTitle,
          badgeLabel: ev.badgeLabel,
          organizer: ev.competition?.organizer,
          summary: ev.competition?.summary_note || ev.competition?.summary,
          url: safeUrl,
          track: ev.track,
          ts: ev.ts,
          dateKey: ev.dateKey,
          monthKey: ev.monthKey,
          timeText: ev.timeText,
          dateOnly: ev.dateOnly,
          sortMinutes: ev.sortMinutes,
        };
      })
      .filter((ev): ev is CompetitionOverlayEvent => ev !== undefined);
    compOverlayLoaded = true;
    compOverlayEnabled = true;
  } catch {
    compOverlayEnabled = false;
    calCompOverlayBtn.title = '竞赛数据暂不可用，请稍后再试';
  } finally {
    compOverlayLoading = false;
    calCompOverlayBtn.disabled = false;
    calCompOverlayLabel.textContent = '叠加竞赛 DDL';
    updateCompetitionOverlayUi();
    applyFilters();
  }
}

function updateCompetitionOverlayUi() {
  calCompOverlayBtn.setAttribute('aria-pressed', String(compOverlayEnabled));
  calLegendComp.hidden = !compOverlayEnabled;
  if (compOverlayLoaded) {
    const matchingCount = compOverlayEvents.filter((ev) => (
      scheduleFilter === 'all' || ev.track === scheduleFilter
    )).length;
    calCompOverlayCount.textContent = String(matchingCount);
    calCompOverlayCount.hidden = false;
  } else {
    calCompOverlayCount.hidden = true;
  }
}

function getFilteredCalendarEvents(): CalendarEvent[] {
  const events: CalendarEvent[] = [];
  for (const notice of filtered) {
    if (notice.campus_only) continue;
    const deadline = extractCalendarEvent(notice, 'deadline');
    const activity = extractCalendarEvent(notice, 'event');
    if (deadline && scheduleFilter !== 'event') events.push(deadline);
    if (activity && activity.dateKey !== deadline?.dateKey && scheduleFilter !== 'deadline') events.push(activity);
  }
  if (compOverlayEnabled) {
    for (const ev of compOverlayEvents) {
      if (scheduleFilter !== 'all' && ev.track !== scheduleFilter) continue;
      events.push(ev);
    }
  }
  return events;
}

function selectCalDay(ymd: string, opts: { scrollToAgenda?: boolean } = {}) {
  const targetYm = ymd.slice(0, 7);
  if (parseYm(targetYm) && targetYm !== calendarMonth) {
    calendarMonth = targetYm;
  }
  selectedCalDate = ymd;
  renderCalendar(Date.now());
  syncUrl();
  if (opts.scrollToAgenda) {
    calDayDetail.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }
}

function renderCalendarGrid(
  ym: string,
  todayYmd: string,
  eventsByDate: Map<string, CalendarEvent[]>,
  now: number,
) {
  const parsed = parseYm(ym) ?? parseYm(getShanghaiParts(now).ym)!;
  const { year, month } = parsed;
  const firstDow = new Date(Date.UTC(year, month - 1, 1)).getUTCDay();
  const leadingDays = (firstDow + 6) % 7;
  const daysInMonth = new Date(Date.UTC(year, month, 0)).getUTCDate();
  const totalCells = Math.ceil((leadingDays + daysInMonth) / 7) * 7;

  const weekRows: HTMLDivElement[] = [];
  for (let rowStart = 0; rowStart < totalCells; rowStart += 7) {
    const weekRow = document.createElement('div');
    weekRow.className = 'cal-week-row';
    weekRow.setAttribute('role', 'row');

    for (let col = 0; col < 7; col += 1) {
      const cellDate = new Date(Date.UTC(year, month - 1, 1 - leadingDays + rowStart + col));
      const ymd = formatUtcYmd(cellDate);
      const inCurrentMonth = cellDate.getUTCFullYear() === year && cellDate.getUTCMonth() + 1 === month;
      const isWeekend = col >= 5;
      const isToday = ymd === todayYmd;
      const isSelected = ymd === selectedCalDate;
      const dayEvents = eventsByDate.get(ymd) ?? [];

      const cell = document.createElement('div');
      cell.className = 'cal-cell';
      cell.setAttribute('role', 'gridcell');
      if (!inCurrentMonth) cell.classList.add('is-outside');
      if (isWeekend) cell.classList.add('is-weekend');
      if (isToday) cell.classList.add('is-today');
      if (isSelected) cell.classList.add('is-selected');
      if (dayEvents.length > 0) cell.classList.add('has-events');

      const head = document.createElement('div');
      head.className = 'cal-cell-head';

      const dayBtn = document.createElement('button');
      dayBtn.type = 'button';
      dayBtn.className = 'cal-day-btn';
      dayBtn.setAttribute('aria-pressed', String(isSelected));
      dayBtn.setAttribute(
        'aria-label',
        `${cellDate.getUTCFullYear()}年${cellDate.getUTCMonth() + 1}月${cellDate.getUTCDate()}日，${scheduleCounts(dayEvents)}`,
      );

      const numSpan = document.createElement('span');
      numSpan.className = 'cal-day-num';
      numSpan.textContent = String(cellDate.getUTCDate());
      dayBtn.append(numSpan);

      if (isToday) {
        const todayBadge = document.createElement('span');
        todayBadge.className = 'cal-today-badge';
        todayBadge.textContent = '今';
        dayBtn.append(todayBadge);
      }

      dayBtn.addEventListener('click', (event) => {
        event.stopPropagation();
        selectCalDay(ymd, { scrollToAgenda: window.innerWidth <= 680 && dayEvents.length > 0 });
      });
      head.append(dayBtn);

      if (dayEvents.length > 0) {
        let worstStatus: 'urgent' | 'upcoming' | 'expired' = 'expired';
        const deadlines = dayEvents.filter((event) => event.kind === 'notice' && event.track === 'deadline');
        const activities = dayEvents.filter((event) => event.kind === 'notice' && event.track === 'event');
        const hasComp = dayEvents.some((event) => event.kind === 'competition');
        for (const ev of deadlines) {
          const st = eventStatus(ev, now, todayYmd);
          if (st === 'urgent') {
            worstStatus = 'urgent';
            break;
          }
          if (st === 'upcoming') worstStatus = 'upcoming';
        }
        const mobileMeta = document.createElement('span');
        mobileMeta.className = 'cal-mobile-meta';
        const indicators = [
          ...(deadlines.length ? [worstStatus] : []),
          ...(activities.length ? ['activity'] : []),
          ...(hasComp ? ['competition'] : []),
        ];
        for (const type of indicators) {
          const dot = document.createElement('span');
          dot.className = 'cal-mobile-dot is-' + type;
          dot.setAttribute('aria-hidden', 'true');
          mobileMeta.append(dot);
        }
        const count = document.createElement('span');
        count.className = 'cal-mobile-count';
        count.textContent = `${dayEvents.length}项`;
        mobileMeta.append(count);
        head.append(mobileMeta);
      }

      cell.append(head);

      if (dayEvents.length > 0) {
        const eventsBox = document.createElement('div');
        eventsBox.className = 'cal-cell-events';
        const preview = dayEvents.slice(0, 3);
        for (const ev of preview) {
          const st = eventStatus(ev, now, todayYmd);
          const chip = document.createElement('button');
          chip.type = 'button';
          if (ev.kind === 'competition') {
            chip.className = 'cal-event-chip is-competition';
            chip.title = `学科竞赛 · ${ev.badgeLabel} ${ev.timeText ? ev.timeText + ' ' : ''}${ev.title}`;
            const label = document.createElement('span');
            label.className = 'cal-track-label';
            label.textContent = '竞赛';
            chip.append(label);
            const titleSpan = document.createElement('span');
            titleSpan.className = 'cal-chip-title';
            titleSpan.textContent = ev.shortTitle;
            chip.append(titleSpan);
          } else {
            const activity = ev.track === 'event';
            chip.className = 'cal-event-chip is-' + (activity ? 'activity' : st);
            chip.title = (activity ? '活动/面试 ' : '截止 ') + (ev.timeText ? ev.timeText + ' ' : '') + ev.notice.title;
            if (activity) {
              const label = document.createElement('span');
              label.className = 'cal-track-label';
              label.textContent = '活动';
              chip.append(label);
            }
            if (ev.timeText) {
              const timeSpan = document.createElement('span');
              timeSpan.className = 'cal-chip-time';
              timeSpan.textContent = ev.timeText;
              chip.append(timeSpan);
            }
            const titleSpan = document.createElement('span');
            titleSpan.className = 'cal-chip-title';
            titleSpan.textContent = ev.notice.title;
            chip.append(titleSpan);
          }
          chip.addEventListener('click', (event) => {
            event.stopPropagation();
            selectCalDay(ymd, { scrollToAgenda: true });
          });
          eventsBox.append(chip);
        }
        if (dayEvents.length > 3) {
          const moreBtn = document.createElement('button');
          moreBtn.type = 'button';
          moreBtn.className = 'cal-more-btn';
          moreBtn.textContent = `+${dayEvents.length - 3} 项`;
          moreBtn.addEventListener('click', (event) => {
            event.stopPropagation();
            selectCalDay(ymd, { scrollToAgenda: true });
          });
          eventsBox.append(moreBtn);
        }
        cell.append(eventsBox);
      }

      cell.addEventListener('click', () => {
        selectCalDay(ymd, { scrollToAgenda: window.innerWidth <= 680 && dayEvents.length > 0 });
      });

      weekRow.append(cell);
    }

    weekRows.push(weekRow);
  }

  calGrid.replaceChildren(...weekRows);
}

function renderCalendarDayDetail(selectedYmd: string, todayYmd: string, dayEvents: CalendarEvent[]) {
  const label = formatDateLabel(selectedYmd, todayYmd);

  const head = document.createElement('div');
  head.className = 'cal-detail-head';

  const titleWrap = document.createElement('div');
  titleWrap.className = 'cal-detail-title-wrap';
  const heading = document.createElement('h4');
  heading.className = 'cal-detail-title';
  heading.textContent = label.fullText;
  const relBadge = document.createElement('span');
  relBadge.className = `cal-rel-badge ${label.relClass}`;
  relBadge.textContent = label.rel;
  titleWrap.append(heading, relBadge);

  const countBadge = document.createElement('span');
  countBadge.className = 'cal-detail-count';
  countBadge.textContent = scheduleCounts(dayEvents);
  head.append(titleWrap, countBadge);

  if (dayEvents.length === 0) {
    const emptyWrap = document.createElement('div');
    emptyWrap.className = 'cal-empty-box';
    const emptyText = document.createElement('p');
    emptyText.className = 'cal-empty-day';
    emptyText.textContent = sourceType === 'campus'
      ? '日历仅展示公开通知的日程。'
      : '当天暂无公开日程';
    emptyWrap.append(emptyText);
    if (sourceType === 'campus') {
      const resetBtn = document.createElement('button');
      resetBtn.type = 'button';
      resetBtn.className = 'cal-jump-btn';
      resetBtn.textContent = '查看全部公开通知';
      resetBtn.addEventListener('click', () => {
        selectType('all');
        applyFilters();
      });
      emptyWrap.append(resetBtn);
    }
    calDayDetail.replaceChildren(head, emptyWrap);
    return;
  }

  const list = document.createElement('ul');
  list.className = 'notices cal-agenda-list';
  list.setAttribute('aria-label', `${label.text} 日程`);
  const now = Date.now();
  list.append(...dayEvents.map((ev) => (
    ev.kind === 'competition'
      ? createCompetitionOverlayNotice(ev, now)
      : createNotice(ev.notice, now, ev.track)
  )));
  calDayDetail.replaceChildren(head, list);
}

function renderCalendarMonthList(
  ym: string,
  todayYmd: string,
  monthEventDates: string[],
  eventsByDate: Map<string, CalendarEvent[]>,
  allEvents: CalendarEvent[],
  now: number,
) {
  const monthTotal = monthEventDates.reduce((sum, dateKey) => sum + (eventsByDate.get(dateKey)?.length ?? 0), 0);

  const head = document.createElement('div');
  head.className = 'cal-month-list-head';
  const heading = document.createElement('h4');
  heading.textContent = `${formatMonthHeading(ym)} 日程清单`;
  const countSpan = document.createElement('span');
  countSpan.className = 'cal-detail-count';
  countSpan.textContent = `共 ${monthTotal} 项`;
  head.append(heading, countSpan);

  if (monthTotal === 0) {
    const emptyWrap = document.createElement('div');
    emptyWrap.className = 'cal-empty-box';
    const emptyText = document.createElement('p');
    emptyText.className = 'cal-empty-day';
    emptyText.textContent = sourceType === 'campus'
      ? '当前筛选为「校内限定」，请切换到全部或公开来源查看日程。'
      : '本月暂无符合筛选条件的公开日程';
    emptyWrap.append(emptyText);

    if (sourceType !== 'campus' && allEvents.length > 0) {
      const nearestFuture = allEvents
        .filter((ev) => ev.ts > now)
        .sort((a, b) => a.ts - b.ts)[0];
      const fallbackLatest = [...allEvents].sort((a, b) => b.ts - a.ts)[0];
      const targetEv = nearestFuture ?? fallbackLatest;
      if (targetEv && targetEv.monthKey !== ym) {
        const targetCount = allEvents.filter((ev) => ev.monthKey === targetEv.monthKey).length;
        const jumpBtn = document.createElement('button');
        jumpBtn.type = 'button';
        jumpBtn.className = 'cal-jump-btn';
        jumpBtn.textContent = `跳转到 ${formatMonthHeading(targetEv.monthKey)}（${targetCount} 项） →`;
        jumpBtn.addEventListener('click', () => {
          calendarMonth = targetEv.monthKey;
          selectedCalDate = '';
          renderCalendar(Date.now());
          syncUrl();
        });
        emptyWrap.append(jumpBtn);
      }
    }

    calMonthList.replaceChildren(head, emptyWrap);
    return;
  }

  const groupsWrap = document.createElement('div');
  groupsWrap.className = 'cal-month-groups';

  for (const dateKey of monthEventDates) {
    const dayEvents = eventsByDate.get(dateKey) ?? [];
    if (dayEvents.length === 0) continue;
    const label = formatDateLabel(dateKey, todayYmd);

    const group = document.createElement('div');
    group.className = 'cal-month-group';
    if (dateKey === selectedCalDate) group.classList.add('is-selected');

    const groupHead = document.createElement('button');
    groupHead.type = 'button';
    groupHead.className = 'cal-month-group-head';
    groupHead.addEventListener('click', () => selectCalDay(dateKey, { scrollToAgenda: true }));

    const dateTitle = document.createElement('span');
    dateTitle.className = 'cal-group-date';
    dateTitle.textContent = `${label.text} · ${label.rel}`;
    const relDot = document.createElement('span');
    relDot.className = `cal-group-pill ${label.relClass}`;
    relDot.textContent = `${dayEvents.length} 项`;
    groupHead.append(dateTitle, relDot);

    const list = document.createElement('ul');
    list.className = 'cal-month-items';

    for (const ev of dayEvents) {
      const li = document.createElement('li');
      li.className = ev.kind === 'competition' ? 'cal-month-item is-competition' : 'cal-month-item';
      const st = eventStatus(ev, now, todayYmd);

      const timeBadge = document.createElement('span');
      const main = document.createElement('div');
      main.className = 'cal-item-main';

      if (ev.kind === 'competition') {
        timeBadge.className = 'cal-item-time is-competition';
        timeBadge.textContent = `${ev.badgeLabel}${ev.timeText ? ' ' + ev.timeText : ''}`;

        const link = document.createElement('a');
        link.className = 'cal-item-link';
        link.href = ev.url;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        link.textContent = ev.title;
        const arrow = document.createElement('span');
        arrow.className = 'ext-arrow';
        arrow.setAttribute('aria-hidden', 'true');
        arrow.textContent = ' ↗';
        link.append(arrow);

        const meta = document.createElement('div');
        meta.className = 'cal-item-meta';
        meta.append(noticeTag('学科竞赛', 'comp-cal-badge'));
        if (ev.organizer) meta.append(noticeTag(ev.organizer));
        const hubLink = document.createElement('a');
        hubLink.className = 'comp-overlay-hub-link';
        hubLink.href = '/competitions/';
        hubLink.textContent = '学科竞赛页 →';
        meta.append(hubLink);

        main.append(link, meta);
      } else {
        const activity = ev.track === 'event';
        timeBadge.className = 'cal-item-time is-' + (activity ? 'activity' : st);
        timeBadge.textContent = (activity ? '活动 ' : '截止 ') + (ev.timeText || '当天');

        const link = document.createElement('a');
        link.className = 'cal-item-link';
        link.href = ev.notice.url;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        link.textContent = ev.notice.title;
        const arrow = document.createElement('span');
        arrow.className = 'ext-arrow';
        arrow.setAttribute('aria-hidden', 'true');
        arrow.textContent = ' ↗';
        link.append(arrow);

        const meta = document.createElement('div');
        meta.className = 'cal-item-meta';
        meta.append(
          noticeSourceTag(ev.notice),
          createKindTag(ev.notice.notice_kind),
        );
        if (ev.notice.category) {
          meta.append(createCategoryTag(ev.notice.category));
        }

        main.append(link, meta);
      }

      li.append(timeBadge, main);
      list.append(li);
    }

    group.append(groupHead, list);
    groupsWrap.append(group);
  }

  calMonthList.replaceChildren(head, groupsWrap);
}

function renderCalendar(now: number) {
  const shToday = getShanghaiParts(now);
  const todayYmd = shToday.ymd;
  const todayYm = shToday.ym;

  if (!parseYm(calendarMonth)) {
    calendarMonth = todayYm;
  }

  const allEvents = getFilteredCalendarEvents();
  const eventsByDate = new Map<string, CalendarEvent[]>();
  for (const ev of allEvents) {
    const bucket = eventsByDate.get(ev.dateKey);
    if (bucket) bucket.push(ev);
    else eventsByDate.set(ev.dateKey, [ev]);
  }
  for (const list of eventsByDate.values()) {
    list.sort((a, b) => {
      if (a.sortMinutes !== b.sortMinutes) return a.sortMinutes - b.sortMinutes;
      if (a.kind === 'notice' && b.kind === 'notice') return compareLatest(a.notice, b.notice);
      if (a.kind !== b.kind) return a.kind === 'notice' ? -1 : 1;
      const titleA = a.kind === 'competition' ? a.title : a.notice.title;
      const titleB = b.kind === 'competition' ? b.title : b.notice.title;
      return titleA.localeCompare(titleB, 'zh-CN');
    });
  }

  const monthEventDates = [...eventsByDate.keys()]
    .filter((dateKey) => dateKey.startsWith(calendarMonth + '-'))
    .sort();

  const monthEvents = monthEventDates.flatMap((dateKey) => eventsByDate.get(dateKey) ?? []);
  const monthTodo = monthEvents.filter((event) => eventStatus(event, now, todayYmd) !== 'expired').length;

  if (!selectedCalDate || !selectedCalDate.startsWith(calendarMonth + '-')) {
    selectedCalDate = defaultSelectedDateForMonth(calendarMonth, monthEventDates, todayYmd);
  }

  calMonthTitle.textContent = formatMonthHeading(calendarMonth);
  calMonthSummary.textContent = monthEvents.length
    ? `本月 ${scheduleCounts(monthEvents)} · ${monthTodo} 项待办`
    : '本月 0 项日程';
  calToday.classList.toggle('is-current', calendarMonth === todayYm && selectedCalDate === todayYmd);

  renderCalendarGrid(calendarMonth, todayYmd, eventsByDate, now);
  renderCalendarDayDetail(selectedCalDate, todayYmd, eventsByDate.get(selectedCalDate) ?? []);
  renderCalendarMonthList(calendarMonth, todayYmd, monthEventDates, eventsByDate, allEvents, now);
  updateCountdowns();
}

function syncUrl() {
  const params = new URLSearchParams();
  const q = search.value.trim();
  if (q) params.set('q', q);
  if (sourceType !== 'all') params.set('type', sourceType);
  if (selectedKind !== 'all') params.set('kind', selectedKind);
  if (selectedCollege) params.set('college', selectedCollege);
  if (selectedCategory) params.set('cat', selectedCategory);
  if (timeDays > 0) params.set('days', String(timeDays));
  if (hasDeadlineOnly) params.set('ddl', '1');
  if (aiOnly) params.set('ai', '1');
  if (relatedOnly) params.set('related', '1');
  if (sortMode !== 'latest') params.set('sort', sortMode);
  if (viewMode === 'calendar') {
    params.set('view', 'calendar');
    if (scheduleFilter !== 'all') params.set('schedule', scheduleFilter);
    if (parseYm(calendarMonth)) params.set('month', calendarMonth);
  }

  const queryString = params.toString();
  const nextUrl = window.location.pathname + (queryString ? '?' + queryString : '') + window.location.hash;
  const currentUrl = window.location.pathname + window.location.search + window.location.hash;
  if (nextUrl !== currentUrl) {
    try {
      history.replaceState(null, '', nextUrl);
    } catch {}
  }
}

function selectType(value: string) {
  const next: SourceType = (['all', 'school', 'college', 'wechat', 'campus'] as const).includes(value as SourceType)
    ? (value as SourceType)
    : 'all';
  sourceType = next;
  if (sourceType === 'campus') {
    selectedKind = 'all';
    selectedCategory = '';
    hasDeadlineOnly = false;
    aiOnly = false;
    relatedOnly = false;
  }
  for (const button of typeButtons) {
    button.setAttribute('aria-pressed', String(button.dataset.type === sourceType));
  }
}

function selectKind(value: string) {
  const next: KindFilter = value === 'upcoming' || value === 'publicity' || value === 'report' ? value : 'all';
  selectedKind = next;
  if (selectedKind !== 'all' && sourceType === 'campus') {
    selectType('all');
  }
  for (const button of kindButtons) {
    button.setAttribute('aria-pressed', String(button.dataset.kind === selectedKind));
  }
}

function selectTimeRange(days: TimeDays) {
  timeDays = days;
  for (const button of timeButtons) {
    button.setAttribute('aria-pressed', String(Number(button.dataset.days) === timeDays));
  }
}

function selectSortMode(mode: SortMode) {
  sortMode = mode;
  for (const button of sortButtons) {
    button.setAttribute('aria-pressed', String(button.dataset.sort === sortMode));
  }
}

function selectSchedule(value: string) {
  scheduleFilter = value === 'deadline' || value === 'event' ? value : 'all';
  for (const button of scheduleButtons) {
    button.setAttribute('aria-pressed', String(button.dataset.schedule === scheduleFilter));
  }
}

function selectView(mode: ViewMode) {
  viewMode = mode;
  for (const button of viewButtons) {
    button.setAttribute('aria-pressed', String(button.dataset.view === viewMode));
  }
  headerCalendarBtn.setAttribute('aria-pressed', String(viewMode === 'calendar'));
  headerCalendarBtn.classList.toggle('is-active', viewMode === 'calendar');
}

function initStateFromUrl() {
  const params = new URLSearchParams(window.location.search);
  const q = params.get('q');
  if (q) search.value = q;

  const type = params.get('type');
  if (type) selectType(type);

  const kind = params.get('kind');
  if ((kind === 'upcoming' || kind === 'publicity' || kind === 'report') && sourceType !== 'campus') {
    selectKind(kind);
  }

  const collegeParam = params.get('college');
  if (collegeParam) selectedCollege = canonicalCollege(collegeParam.trim()) ?? '';

  const cat = params.get('cat');
  if (cat && sourceType !== 'campus') selectedCategory = cat.trim();

  const days = Number(params.get('days'));
  if (days === 7 || days === 30 || days === 90) selectTimeRange(days);

  const ddl = params.get('ddl');
  if ((ddl === '1' || ddl === 'true') && sourceType !== 'campus') hasDeadlineOnly = true;

  const ai = params.get('ai');
  if ((ai === '1' || ai === 'true') && sourceType !== 'campus') aiOnly = true;

  const sort = params.get('sort');
  const configured = hasProfile(profileControls.profile);
  if (sort === 'deadline' || sort === 'latest' || (sort === 'match' && configured)) selectSortMode(sort);
  relatedOnly = configured && sourceType !== 'campus' && params.get('related') === '1';
  selectSchedule(params.get('schedule') ?? 'all');

  const month = params.get('month');
  if (month && parseYm(month)) calendarMonth = month;

  const view = params.get('view');
  selectView(view === 'calendar' ? 'calendar' : 'list');

  updateSearchUi();
}

function applyFilters() {
  updateSearchUi();
  if (loading || !retryLoad.hidden) return;

  const rawQuery = search.value.trim();
  const query = rawQuery.toLowerCase();
  const terms = query ? query.split(/\s+/) : [];
  const now = Date.now();

  if (sourceType === 'campus') {
    selectedKind = 'all';
    selectedCategory = '';
    hasDeadlineOnly = false;
    aiOnly = false;
    relatedOnly = false;
  }
  if (!hasAiSummaries) aiOnly = false;

  profileMatches.clear();
  const profile = profileControls.profile;
  if (hasProfile(profile)) {
    for (const notice of notices) {
      if (!notice.campus_only) profileMatches.set(notice, matchNotice(notice, profile, new Date(now)));
    }
  }
  renderTypeCounts(terms, now);
  renderKindFilter(terms, now);
  renderCategoryChips(terms, now);
  renderActionPills(terms, now);
  renderActiveFilters(rawQuery);
  if (!collegeMenu.hidden) renderCollegeOptions();

  filtered = notices.filter((notice) => matchesFilters(notice, terms, now));
  if (sortMode === 'deadline') {
    filtered.sort((a, b) => compareDeadline(a, b, now));
  } else if (sortMode === 'match') {
    const score = (notice: Notice) => notice.campus_only ? -1 : profileMatches.get(notice)?.score ?? -1;
    filtered.sort((a, b) => (score(b) - score(a)) || compareLatest(a, b));
  }

  const calEventsCount = getFilteredCalendarEvents().length;
  calendarViewCount.textContent = String(calEventsCount);
  updateCompetitionOverlayUi();

  if (viewMode === 'calendar') {
    resultsHeading.textContent = '在线日历';
    message.textContent = calEventsCount
      ? `共 ${calEventsCount} 项公开日程`
      : '当前筛选下暂无公开日程';
    noticesList.hidden = true;
    noticesList.replaceChildren();
    showMore.hidden = true;
    resultsFooter.hidden = true;
    calendarPanel.hidden = false;
    renderCalendar(now);
  } else {
    resultsHeading.textContent = '通知列表';
    message.textContent = filtered.length
      ? '共 ' + filtered.length + ' 条通知'
      : notices.length ? '没有符合筛选条件的通知。' : '暂无通知。';
    calendarPanel.hidden = true;
    noticesList.hidden = false;
    noticesList.replaceChildren();
    displayed = 0;
    appendPage();
  }

  syncUrl();
}

async function loadExportTime(): Promise<number | undefined> {
  try {
    const response = await fetch('/data/metadata.json', {
      cache: 'no-cache',
      signal: AbortSignal.timeout(5_000),
    });
    if (!response.ok) return;
    const metadata: unknown = await response.json();
    if (!metadata || typeof metadata !== 'object' || !('generated_at' in metadata)) return;
    const value = metadata.generated_at;
    if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/.test(value)) return;
    const timestamp = Date.parse(value);
    return Number.isFinite(timestamp) ? timestamp : undefined;
  } catch {
    return undefined;
  }
}

function showUpdateTime(label: string, timestamp: number) {
  const time = document.createElement('time');
  time.dateTime = new Date(timestamp).toISOString();
  time.textContent = updateFormat.format(timestamp) + '（北京时间）';
  sourceStatus.replaceChildren(label + ' ', time);
}

async function refresh() {
  sourceStatus.textContent = '';
  loading = true;
  retryLoad.hidden = true;
  message.textContent = '正在加载通知…';
  const [noticeData, sourceData] = await Promise.allSettled([
    loadRecords('notices'), loadRecords('sources'),
  ]);
  loading = false;
  if (noticeData.status === 'rejected') {
    message.textContent = '通知加载失败，请稍后重试。';
    retryLoad.hidden = false;
    return;
  }

  notices = noticeData.value.records
    .map(parseNotice)
    .filter((notice): notice is Notice => notice !== undefined)
    .sort(compareLatest);

  const sources = sourceData.status === 'fulfilled'
    ? sourceData.value.records
        .filter((record) => !privateImTypes.some((type) => type === record.type)
          && record.visibility !== 'private_only')
        .map(parseSource)
    : [];

  const collegeSet = new Set<string>();
  for (const item of sources) {
    if (item.college && item.college !== cisCollege) collegeSet.add(item.college);
  }
  for (const item of notices) {
    if (item.college && item.college !== cisCollege) collegeSet.add(item.college);
  }
  if (sources.some((source) => source.college === cisCollege) || notices.some((notice) => notice.college === cisCollege)) {
    collegeSet.add(cisCollege);
  }
  const hasCis = collegeSet.delete(cisCollege);
  const sortedColleges = [...collegeSet].sort((a, b) => a.localeCompare(b, 'zh-CN'));
  allColleges = hasCis ? [cisCollege, ...sortedColleges] : sortedColleges;
  profileControls.setColleges(allColleges);

  const categoryTotals = new Map<string, number>();
  hasAiSummaries = false;
  for (const notice of notices) {
    if (notice.campus_only) continue;
    if (notice.ai_summary === true) hasAiSummaries = true;
    if (notice.category) {
      categoryTotals.set(notice.category, (categoryTotals.get(notice.category) ?? 0) + 1);
    }
  }
  allCategories = [...categoryTotals.entries()]
    .sort((a, b) => {
      const rankDiff = categoryRank(a[0]) - categoryRank(b[0]);
      if (rankDiff !== 0) return rankDiff;
      return (b[1] - a[1]) || a[0].localeCompare(b[0], 'zh-CN');
    })
    .map(([label]) => label);

  const latest = sources.reduce((last, source) => {
    const timestamp = Date.parse(source.last_ok_at || '');
    return timestamp > last ? timestamp : last;
  }, 0);
  if (noticeData.value.sample) {
    sourceStatus.textContent = '本地示例数据';
  } else if (latest) {
    showUpdateTime('来源最近采集', latest);
  } else {
    sourceStatus.textContent = '服务器更新时间暂不可用';
  }

  renderKpis(Date.now());
  applyFilters();

  if (!noticeData.value.sample) {
    const exportedAt = await loadExportTime();
    if (exportedAt !== undefined) showUpdateTime('服务器数据更新', exportedAt);
  }
}

function openCalendarView(scrollToBoard = false) {
  if (sourceType === 'campus') selectType('all');
  selectView('calendar');
  applyFilters();
  if (scrollToBoard) {
    noticesSection.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }
}

function darkTheme() {
  return document.documentElement.dataset.theme
    ? document.documentElement.dataset.theme === 'dark'
    : colorPreference.matches;
}

function updateThemeButton() {
  const isDark = darkTheme();
  const label = isDark ? '切换浅色模式' : '切换深色模式';
  themeButton.setAttribute('aria-label', label);
  themeButton.title = label;
  moonIcon.hidden = isDark;
  sunIcon.hidden = !isDark;
}

themeButton.hidden = false;
updateThemeButton();
themeButton.addEventListener('click', () => {
  const theme = darkTheme() ? 'light' : 'dark';
  document.documentElement.dataset.theme = theme;
  try {
    localStorage.setItem('swu-notice-theme', theme);
  } catch {}
  updateThemeButton();
});
colorPreference.addEventListener('change', updateThemeButton);

filters.addEventListener('submit', (event) => event.preventDefault());
search.addEventListener('input', applyFilters);
search.addEventListener('keydown', (event) => {
  if (event.key === 'Escape') {
    if (search.value) {
      search.value = '';
      applyFilters();
    }
    search.blur();
  }
});
searchClear.addEventListener('click', () => {
  search.value = '';
  applyFilters();
  search.focus();
});

for (const button of timeButtons) {
  button.addEventListener('click', () => {
    const days = Number(button.dataset.days);
    selectTimeRange(days === 7 || days === 30 || days === 90 ? days : 0);
    applyFilters();
  });
}

for (const button of sortButtons) {
  button.addEventListener('click', () => {
    const mode = button.dataset.sort;
    selectSortMode(mode === 'deadline' || mode === 'match' ? mode : 'latest');
    applyFilters();
  });
}

for (const button of typeButtons) {
  button.addEventListener('click', () => {
    selectType(button.dataset.type || 'all');
    applyFilters();
  });
}

for (const button of kindButtons) {
  button.addEventListener('click', () => {
    const kind = button.dataset.kind || 'all';
    selectKind(selectedKind === kind && kind !== 'all' ? 'all' : kind);
    applyFilters();
  });
}

for (const button of viewButtons) {
  button.addEventListener('click', () => {
    selectView(button.dataset.view === 'calendar' ? 'calendar' : 'list');
    applyFilters();
  });
}

headerCalendarBtn.addEventListener('click', () => {
  if (viewMode === 'calendar') {
    selectView('list');
    applyFilters();
  } else {
    openCalendarView(true);
  }
});

heroCalendarBtn.addEventListener('click', () => openCalendarView(true));
ddlStripCalBtn.addEventListener('click', () => openCalendarView(true));
ddlStripToggle.addEventListener('click', () => {
  ddlStripExpanded = !ddlStripExpanded;
  renderDdlStrip(Date.now());
});

calPrev.addEventListener('click', () => {
  calendarMonth = shiftYm(calendarMonth, -1);
  selectedCalDate = '';
  renderCalendar(Date.now());
  syncUrl();
});

calNext.addEventListener('click', () => {
  calendarMonth = shiftYm(calendarMonth, 1);
  selectedCalDate = '';
  renderCalendar(Date.now());
  syncUrl();
});

calToday.addEventListener('click', () => {
  const today = getShanghaiParts(Date.now());
  calendarMonth = today.ym;
  selectedCalDate = today.ymd;
  renderCalendar(Date.now());
  syncUrl();
});

cisFilter.addEventListener('click', () => {
  const college = profileControls.profile.college ?? cisCollege;
  selectedCollege = selectedCollege === college ? '' : college;
  closeCollegeMenu(false);
  applyFilters();
});

collegeTrigger.addEventListener('click', () => {
  if (collegeMenu.hidden) openCollegeMenu();
  else closeCollegeMenu(false);
});
collegeSearch.addEventListener('input', renderCollegeOptions);
collegeSearch.addEventListener('keydown', (event) => {
  if (event.key === 'Escape') {
    event.stopPropagation();
    closeCollegeMenu(true);
  }
});
document.addEventListener('click', (event) => {
  if (!collegeMenu.hidden && event.target instanceof Node && !collegePicker.contains(event.target)) {
    closeCollegeMenu(false);
  }
});

hasDeadlineBtn.addEventListener('click', () => {
  hasDeadlineOnly = !hasDeadlineOnly;
  if (hasDeadlineOnly && sourceType === 'campus') selectType('all');
  applyFilters();
});

relatedOnlyBtn.addEventListener('click', () => {
  relatedOnly = !relatedOnly;
  applyFilters();
});

for (const button of scheduleButtons) {
  button.addEventListener('click', () => {
    selectSchedule(button.dataset.schedule ?? 'all');
    selectedCalDate = '';
    applyFilters();
  });
}

calCompOverlayBtn.addEventListener('click', () => {
  if (compOverlayEnabled) {
    compOverlayEnabled = false;
    updateCompetitionOverlayUi();
    applyFilters();
  } else {
    void enableCompetitionOverlay();
  }
});

aiOnlyBtn.addEventListener('click', () => {
  aiOnly = !aiOnly;
  if (aiOnly && sourceType === 'campus') selectType('all');
  applyFilters();
});

statDdl.addEventListener('click', () => {
  hasDeadlineOnly = !hasDeadlineOnly;
  if (hasDeadlineOnly) {
    if (sourceType === 'campus') selectType('all');
    selectSortMode('deadline');
    if (viewMode !== 'list') selectView('list');
  }
  applyFilters();
  if (hasDeadlineOnly) {
    noticesSection.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }
});

statCampus.addEventListener('click', () => {
  const activating = sourceType !== 'campus';
  selectType(activating ? 'campus' : 'all');
  if (activating && viewMode === 'calendar') selectView('list');
  applyFilters();
  if (activating) {
    noticesSection.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }
});

clearFilters.addEventListener('click', () => {
  search.value = '';
  selectType('all');
  selectKind('all');
  selectTimeRange(0);
  selectedCollege = '';
  selectedCategory = '';
  hasDeadlineOnly = false;
  aiOnly = false;
  relatedOnly = false;
  selectSchedule('all');
  closeCollegeMenu(false);
  applyFilters();
  if (window.matchMedia('(pointer: fine)').matches) search.focus();
});

document.addEventListener('keydown', (event) => {
  if (event.key === '/' && !event.ctrlKey && !event.metaKey && !event.altKey) {
    const active = document.activeElement;
    const isEditable = active instanceof HTMLElement && (
      active.tagName === 'INPUT' ||
      active.tagName === 'TEXTAREA' ||
      active.tagName === 'SELECT' ||
      active.isContentEditable
    );
    if (!isEditable) {
      event.preventDefault();
      search.focus();
      search.select();
    }
  } else if (event.key === 'Escape' && !collegeMenu.hidden) {
    closeCollegeMenu(true);
  }
});

showMore.addEventListener('click', () => {
  const firstNew = displayed;
  appendPage();
  noticesList.children[firstNew]?.querySelector('a')?.focus();
});
retryLoad.addEventListener('click', refresh);

initStateFromUrl();
setInterval(updateCountdowns, 60_000);
void refresh();
