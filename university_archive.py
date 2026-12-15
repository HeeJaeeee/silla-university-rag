"""Collect public Silla University pages and dated archives into a resumable queue."""

import argparse
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from hashlib import sha256
import gzip
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore, Lock
from time import monotonic, sleep
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile
from io import BytesIO

from bs4 import BeautifulSoup
import httpx
import pymupdf

from rag import Chunk, ROOT
from source_cache import official_request
from university_sources import IGNORE, MOBILE_PHONE, _body, _sections, _table_grid, _text

START = '2021-01-01'
MAIN = 'https://www.silla.ac.kr/ko/index.php'
CATALOG = ROOT / 'data' / 'university_catalog.json'
AGENT = 'SillaAcademicIndex/1.0'
DATE = re.compile(r'(?<!\d)(20\d\d)[.\-/]\s*(\d{1,2})[.\-/]\s*(\d{1,2})(?!\d)')
ACADEMIC = re.compile(r'(20\d\d)학년도\s*(?:입학자|신입생).{0,25}(?:편람|교육과정|졸업)')
EFFECTIVE = re.compile(r'(?<!\d)(20\d\d)\s*(?:학년도(?:\s*[-./]?\s*([12])\s*학기)?|[-./]\s*([12])\s*학기)')
PRIVATE = re.compile(r'주민등록번호|(?:합격자|선발자|수강생|참가자|신청자|당첨자)\s*(?:개인\s*)?명단')
PROTECTED_ATTACHMENT = re.compile(r'(?:\b(?:pw|pwd|password)\b|비밀번호|암호)\s*[:=]?\s*[A-Za-z]*\d{3,}', re.I)
FORMS = re.compile(r'로그인|마이페이지|온라인신문고|총장에게\s*바란다|공익신고|비공개|비밀글|Q\s*&\s*A|질문과\s*답변|민원신청', re.I)
ACCESS_TITLE = re.compile(r'^\s*(?:로그인|마이페이지|비공개|비밀글)\s*$|로그인이\s*필요|지금\s*로그인\s*하시겠|열람\s*권한이\s*없', re.I)
RESTRICTED_ROUTE = re.compile(
    r'(?:^|[/._-])(?:login|logout|member|auth|sso|mypage|myaccount|admin|write|passwd|password|private|qna)(?:$|[/._-])'
    r'|(?:qna|opinion|openpresident|freeboard|praise|market|lostfound|houseagent)\d*_?$', re.I)
PRIVATE_HOSTS = {'nsti', 'portal', 'club', 'sgsc', 'etp', 'rnd'}
AUTH_ALERT = re.compile(r'''alert\s*\(\s*["'][^"'\n]*(?:로그인|권한|비공개|비밀글)[^"'\n]*["']\s*\)''', re.I)
ORG_CODES = {'organization', 'headquarters', 'linkuniv', 'linkgraduate', 'appendage', 'affiliatedorgn',
             'research', 'cooperation', 'etc', 'univ2025', 'univ2026', 'univ2027'}
SECRET = re.compile(r'(?<!\d)\d{6}\s*-\s*[1-8]\d{6}(?!\d)')
ACCESS_CODE = re.compile(r'(?:출입\s*(?:번호|코드|비밀번호)|도어락\s*비밀번호)\s*[:：=]?\s*[#*]?\d{3,}', re.I)
HTML_PARAMS = {'pCode', 'idx', 'mode', 'pg', 'num', 'CgCode', 'sidx', 'f', 'fn'}
FILE = re.compile(r'\.(?:pdf|docx|hwpx|hwp|xlsx|pptx)(?:\b|$)', re.I)
DOWNLOAD_MODES = {'fd', 'fdn'}
KINDS = {'map': 0, 'directory': 0, 'sitemap': 0, 'page': 1, 'list': 2, 'post': 2, 'file': 2}
RETRY_STATUSES = ('fetch_or_parse_error', 'http_408', 'http_425', 'http_429', 'http_500', 'http_502',
                  'http_503', 'http_504', 'attachment_timeout')
PDF_LOCK = Lock()
LANE_WEIGHTS = {'current': 30, 'historical': 50, 'ocr': 20}


@dataclass(frozen=True)
class Task:
    url: str
    kind: str
    title: str = ''
    published: str | None = None
    parent: str = ''
    standing: bool = False
    area: str = ''


def canonical(base, href):
    try:
        parts = urlsplit(urljoin(base, href))
        host = (parts.hostname or '').lower()
        port = parts.port
    except ValueError:
        return None
    if (parts.scheme not in {'http', 'https'} or parts.username or parts.password
            or port not in (None, 80, 443)
            or (host != 'silla.ac.kr' and not host.endswith('.silla.ac.kr'))):
        return None
    if host == 'silla.ac.kr':
        host = 'www.silla.ac.kr'
    allowed = HTML_PARAMS
    if host == 'dorm.silla.ac.kr' and parts.path == '/loadPage.do':
        allowed = allowed | {'jspPage', 'menuId'}
    if host == 'lincpm.silla.ac.kr' and parts.path == '/pages/sub.htm':
        allowed = allowed | {'nav_code'}
    if host == 'www.silla.ac.kr' and 'pCode=sillacalendar' in parts.query:
        allowed = allowed | {'y', 'm'}
    if parts.path == '/Share/contFileDown.php':
        allowed = allowed | {'cCode'}
    query = {k: v for k, v in parse_qsl(parts.query) if k in allowed}
    if query.get('mode') == 'list':
        query.pop('mode')
    if query.get('pg') == '1' or query.get('mode') in DOWNLOAD_MODES | {'view'}:
        query.pop('pg', None)
    path = parts.path or '/'
    if path.endswith('/') and query.get('pCode'):
        path += 'index.php'
    return urlunsplit(('https', host, path, urlencode(sorted(query.items())), ''))


def excluded_task(task):
    if not canonical(task.url, task.url):
        return 'unofficial_source'
    parts = urlsplit(task.url)
    query = dict(parse_qsl(parts.query))
    route = query.get('pCode', '')
    mode = query.get('mode', '')
    if (parts.hostname.split('.')[0] in PRIVATE_HOSTS
            or any(RESTRICTED_ROUTE.search(value) for value in
                   (unquote(parts.path), route, mode, query.get('jspPage', '')))
            or (parts.hostname == 'dorm.silla.ac.kr' and query.get('menuId') == '00093')
            or ACCESS_TITLE.search(task.title)):
        return 'restricted_page'
    if PRIVATE.search(task.title):
        return 'excluded_personal'
    if task.kind == 'file' and PROTECTED_ATTACHMENT.search(task.title):
        return 'restricted_attachment'
    return None


def catalog_seeds():
    entries = json.loads(CATALOG.read_text(encoding='utf-8'))
    return [Task(url, entry['kind'], entry['title'], standing=entry.get('standing', False), area=entry['area'])
            for entry in entries
            if (url := canonical(MAIN, entry['url']))]


def coverage_priorities(path):
    if not path or not path.is_file():
        return {}, []
    report = json.loads(path.read_text(encoding='utf-8'))
    gaps = Counter()
    seeds = {}

    def prioritize(raw, title, area):
        if url := canonical(MAIN, raw):
            gaps[url] += 1
            parts = urlsplit(url)
            mode = dict(parse_qsl(parts.query)).get('mode')
            is_file = mode in DOWNLOAD_MODES or FILE.search(parts.path)
            kind = 'file' if is_file else 'post' if mode == 'view' else 'page'
            task = Task(url, kind, title, area=area)
            if not excluded_task(task):
                seeds.setdefault(url, task)

    for cell in report.get('coverage_matrix', {}).get('cells', []):
        if cell['status'] in ('verified', 'restricted'):
            continue
        for source in cell['sources']:
            raw = source if isinstance(source, str) else source['url']
            prioritize(raw, cell['topic'], cell['area'])
    for result in report.get('dialogue', {}).values():
        for turn in result.get('turns', []):
            if turn['state'] in ('source_missing', 'extraction_miss'):
                for source in turn.get('expected_sources', []):
                    prioritize(source, turn['area'] + ' 공개 자료', turn['area'])
    return gaps, list(seeds.values())


def historical_seeds():
    return [
        Task(MAIN + '?idx=16983&mode=view&pCode=class0102', 'post', '2021학년도 입학자 교육과정_전공'),
        Task(MAIN + '?idx=19387&mode=view&pCode=class0102', 'post', '2022학년도 입학자 교육과정_전공'),
        Task(MAIN + '?pCode=class0101', 'page', '입학자 교육과정 편람'),
        Task(MAIN + '?pCode=1592286729', 'page', '2022학년도 입학자 교육과정 편람'),
        Task(MAIN + '?idx=19763&mode=view&pCode=councilagenda', 'post', '2021학년도 결산 이사회 회의록'),
        Task(MAIN + '?idx=19247&mode=fdn&num=1&pCode=councilagenda', 'file',
             '법인 제456차 이사회 회의록', area='대학 공지·공시'),
        Task(MAIN + '?idx=19763&mode=fdn&num=1&pCode=councilagenda', 'file',
             '법인 제459차 이사회 회의록', area='대학 공지·공시'),
        Task(MAIN + '?idx=25126&mode=view&pCode=gnotice', 'post',
             '2025학년도 1학기 자매대학 파견 교환학생 선발 공고', area='국제교류'),
        Task(MAIN + '?idx=26164&mode=view&pCode=gnotice', 'post',
             '2025학년도 2학기 자비교환학생 모집', area='국제교류'),
        Task(MAIN + '?idx=27032&mode=view&pCode=gnotice', 'post',
             '2026학년도 1학기 일본 자매대학 파견 교환학생 선발', area='국제교류'),
        Task(MAIN + '?idx=32484&mode=view&pCode=gnotice', 'post',
             '2027학년도 1학기 일본 자매대학 파견 교환학생 선발', area='국제교류'),
        Task(MAIN + '?pCode=colregister03', 'page', '교류 학점인정', standing=True, area='국제교류'),
        Task('https://ai.silla.ac.kr/ai/index.php?idx=571&mode=view&pCode=SUB5000001', 'post',
             '현장실습 교육과정 시행세칙', area='진로·취창업'),
        Task('https://ai.silla.ac.kr/ai/index.php?idx=571&mode=fdn&num=4&pCode=SUB5000001', 'file',
             '현장실습교육과정 시행세칙.pdf', '2024-10-10',
             'https://ai.silla.ac.kr/ai/index.php?idx=571&mode=view&pCode=SUB5000001', area='진로·취창업'),
        Task('https://icgrad.silla.ac.kr/icgrad/index.php?idx=128225&mode=view&pCode=notice', 'post',
             '신라대학교 대학원 학사안내', area='입학·대학원'),
        Task('https://engedu.silla.ac.kr/engedu/index.php?idx=2968&mode=fdn&num=2&pCode=SUB5000001',
             'file', '2025학년도 1학기 자매대학 파견 교환학생 선발 공고', area='국제교류'),
        Task('https://japedu.silla.ac.kr/japedu/index.php?idx=3317&mode=fdn&num=2&pCode=SUB5000001',
             'file', '2025학년도 1학기 교환학생 파견 조건과 기숙사 안내', area='국제교류'),
        Task('https://www.silla.ac.kr/cyber/index.php?idx=1227&mode=view&pCode=sillanews',
             'post', '2022 신라대학교 취업박람회', area='진로·취창업'),
        Task('https://ipsi.silla.ac.kr/ipsi/index.php?pCode=1620278258', 'page', '2021년 수시 입시결과'),
        Task('https://ipsi.silla.ac.kr/ipsi/index.php?pCode=sihandbk', 'page', '2022학년도 수시모집요강'),
        Task('https://www.silla.ac.kr/ko/index.php?pCode=organization', 'page', '대학 전체조직도'),
        Task('https://www.silla.ac.kr/ko/index.php?idx=336&pCode=appendage', 'page', '인권센터 담당 업무'),
        Task('https://www.silla.ac.kr/ko/index.php?pCode=affiliatedorgn', 'page', '부설기관 안내'),
        Task('https://www.silla.ac.kr/ko/index.php?pCode=stucounsel', 'page', '학생상담센터'),
        Task('https://www.silla.ac.kr/ko/index.php?pCode=library1', 'page', '도서관 대출과 이용 시간'),
        Task('https://counsel.silla.ac.kr/counsel/index.php?pCode=useinfo', 'page', '학생상담센터 이용안내'),
        Task('https://counsel.silla.ac.kr/counsel/index.php?pCode=sitemap', 'map', '학생상담센터 사이트맵'),
        Task('https://hrc.silla.ac.kr/hrc/index.php?pCode=SUB1000001', 'page', '인권센터 소개'),
        Task('https://hrc.silla.ac.kr/hrc/index.php?pCode=sitemap', 'map', '인권센터 사이트맵'),
        Task('https://grad.silla.ac.kr/grad/index.php?pCode=regulation', 'page', '일반대학원 학칙'),
        Task('https://grad.silla.ac.kr/grad/index.php?idx=1276&mode=view&pCode=notice', 'post', '2026학년도 일반대학원 학사안내'),
        Task('https://www.silla.ac.kr/ko/index.php?idx=25807&mode=view&pCode=gnotice', 'post', '학생상담센터 개인상담 이용안내'),
        Task('https://www.silla.ac.kr/ko/index.php?idx=269&pCode=headquarters', 'page', '교육혁신본부 학생상담센터 안내'),
        Task('https://www.silla.ac.kr/ko/index.php?CgCode=2&pCode=stufaq', 'page', '학생증 발급 FAQ'),
        Task('https://www.silla.ac.kr/ko/index.php?idx=381&pCode=headquarters&sidx=386', 'page', '학생팀 업무 안내'),
        Task('https://www.silla.ac.kr/ko/index.php?pCode=univ2026', 'map', '신라대학교 학과 사이트'),
    ]


def find_date(text):
    match = DATE.search(text)
    if match:
        try:
            return date(*map(int, match.groups())).isoformat()
        except ValueError:
            pass
    return None


def effective_period(label):
    """Read an explicit academic period. Revision notices and datelines are separate."""
    matches = {(int(match[1]), int(match[2] or match[3]) if match[2] or match[3] else None)
               for match in EFFECTIVE.finditer(label.split('※', 1)[0])}
    return next(iter(matches)) if len(matches) == 1 else (None, None)


def checked_on():
    return datetime.now(timezone(timedelta(hours=9))).date().isoformat()


def record(task, title, text, published, section, page=None, *, period_heading=''):
    clean = ACCESS_CODE.sub('[출입정보 생략]', SECRET.sub('[개인번호 생략]', MOBILE_PHONE.sub('[휴대전화 생략]', text)))
    year = ACADEMIC.search(title)
    effective_year, semester = effective_period(period_heading)
    if effective_year is None:
        effective_year, semester = effective_period(title)
    admission_year = ACADEMIC.search(period_heading) or year
    key = sha256(f'{task.url}\0{section}\0{page}'.encode()).hexdigest()[:24]
    link = task.url + (f'#page={page}' if page else '')
    department = urlsplit(task.url).hostname or '신라대학교'
    if department == 'www.silla.ac.kr':
        department = '신라대학교'
    prefix = f'게시일 {published}\n' if published else ''
    if task.standing and task.kind in {'page', 'directory'} and section != '공식 게시물':
        section = '상시 안내 · ' + section
    return Chunk('archive-' + key, prefix + clean, department, int(year[1]) if year else None,
                 title[:300], link, page, published, section, effective_year=effective_year, semester=semester,
                 admission_year=int(admission_year[1]) if admission_year else None, checked_at=checked_on())


def attachment_tasks(task, node, title, published):
    for anchor in node.select('a[href]'):
        url = canonical(task.url, anchor['href'])
        label = _text(anchor)
        if not url:
            continue
        parts = urlsplit(url)
        query = dict(parse_qsl(parts.query))
        if (query.get('mode') in DOWNLOAD_MODES or FILE.search(parts.path) or FILE.search(label)
                or (parts.path.lower() == '/share/filedown.php' and FILE.search(query.get('f', '')))
                or (parts.path == '/Share/contFileDown.php' and query.get('cCode', '').isdigit())):
            label = query.get('fn', '').strip() or label
            attachment = Task(url, 'file', f'{title} · {label}' if label else title, published, task.url)
            if not excluded_task(attachment):
                yield attachment
    for image in node.select('img[src]'):
        url = canonical(task.url, image['src'])
        if not url or not re.fullmatch(r'/_Data/Editor/[^/]+\.(?:png|jpe?g)', urlsplit(url).path, re.I):
            continue
        label = image.get('alt', '').strip() or '본문 안내 이미지'
        attachment = Task(url, 'file', f'{title} · {label}', published, task.url)
        if not excluded_task(attachment):
            yield attachment


def table_records(task, body, title, published):
    for index, table in enumerate(body.select('table'), 1):
        rows = _table_grid(table)
        if len(rows) < 2 or table.find_parent('table'):
            continue
        head = len(table.thead.find_all('tr')) if table.thead else 1
        if not table.thead and not table.tr.find('th') and not re.match(r'구\s*분|수강학점', rows[0][0]):
            continue
        heading = _text(table.caption)
        nearest = ''
        topic = table
        while topic is not body:
            nearest = next((_text(node) for node in topic.find_previous_siblings(limit=6)
                            if node.name in {'h3', 'h4', 'h5', 'h6', 'p', 'strong'} and _text(node)), '')
            if nearest:
                heading = heading or nearest
                break
            topic = topic.parent
        if PRIVATE.search(heading) or PRIVATE.search(' '.join(rows[0])):
            continue
        headers = [' / '.join(dict.fromkeys(row[col] for row in rows[:head] if col < len(row) and row[col]))
                   for col in range(len(rows[0]))]
        for number, row in enumerate(rows[head:], 1):
            cells = [f'{label}: {value}' for label, value in zip(headers, row, strict=False) if label and value]
            text = ' | '.join(cells)
            if len(cells) < 2 or len(text) > 720 or not re.search(r'\d', text):
                continue
            section = f'공식 표 · {index}-{number}'
            context = '\n'.join(dict.fromkeys(value for value in (heading, nearest) if value))
            yield record(task, title, f'{context}\n{text}' if context else text, published, section,
                         period_heading=nearest or heading)


def navigation_tasks(task, links):
    found = {}
    for anchor in links:
        title = _text(anchor)
        href = canonical(task.url, anchor['href'])
        if not href or not title or href == task.url or FORMS.search(title):
            continue
        parts = urlsplit(href)
        query = dict(parse_qsl(parts.query))
        if FILE.search(parts.path) or query.get('mode') in DOWNLOAD_MODES | {'view'} or 'pg' in query:
            continue
        if not parts.query and not (parts.path.endswith('/') or parts.path.endswith('/index.php')):
            continue
        kind = 'page'
        if query.get('pCode') == 'sitemap':
            kind = 'map'
        elif (parts.netloc != urlsplit(task.url).netloc and not parts.query) or query.get('pCode') in ORG_CODES:
            kind = 'directory'
        child = Task(href, kind, title, parent=task.url)
        if not excluded_task(child):
            found.setdefault(href, child)
    return list(found.values())


def inspect_html(task, content):
    soup = BeautifulSoup(content, 'html.parser')
    page = soup.select_one('#contents, #content, main, .sub-container, .cont.facility, .contOutput')
    if ((page and page.select_one('form input[type="password"]'))
            or (not page and any(AUTH_ALERT.search(node.get_text()) for node in soup.select('script:not([src])')))):
        return [], [], 'restricted_page'
    if task.kind == 'map':
        links = (page or soup).select('.sitemap-list a[href], .sitemap-slist a[href]')
        if not links:
            links = soup.select('#gnb a[href], nav a[href]')
        if urlsplit(task.url).netloc == 'www.silla.ac.kr':
            links += [a for a in soup.select('a[href]') if '.silla.ac.kr' in a['href']
                      and 'www.silla.ac.kr' not in a['href']]
        found = navigation_tasks(task, links)
        return [], found, 'discovered' if found else 'no_navigation'
    discovery = []
    if task.kind == 'directory':
        links = page.select('a[href]') if page else []
        parts = urlsplit(task.url)
        if not parts.query:
            links += soup.select('#gnb a[href], nav a[href], a[href*="pCode=sitemap"]')
        discovery = navigation_tasks(task, links)
    if page is None:
        return [], discovery, 'discovered' if discovery else 'no_public_body'

    view = page.select_one('.board-view-wrap')
    if task.kind == 'post' or view:
        body = page.select_one('#boardContents, .board-view-contents')
        if body is None:
            return [], [], 'no_public_body'
        heading = view or page
        title = (_text(heading.select_one('.board-view-title h2, .board-view-title h3, .board-view-title h4'))
                 or _text(heading.select_one('h4, .subject, .ptit')) or task.title)
        if title in {'이전글이 없습니다.', '다음글이 없습니다.'}:
            title = task.title
        published = find_date(_text((view or page).select_one('.pdate, .date, time'))) or task.published
        year = ACADEMIC.search(title)
        if not published or (published < START and not (year and int(year[1]) >= 2021)):
            return [], [], 'outside_dates' if published else 'undated_post'
        if PRIVATE.search(title):
            return [], [], 'excluded_personal'
        if ACCESS_TITLE.search(title) or view and view.select_one('img[alt*="비밀글"], img[alt*="비공개"]'):
            return [], [], 'restricted_page'
        attachments = list(attachment_tasks(task, view or page, title, published))
        for node in body.select(IGNORE):
            node.decompose()
        text = _body(body).strip()
        rows = [record(task, title, text, published, '공식 게시물')] if text else []
        rows.extend(table_records(task, body, title, published))
        return rows, attachments, 'indexed' if rows else 'no_text'

    board = page.select_one('.board-wrap')
    if board:
        items, dates, rows = [], [], []
        modified = find_date(_text(page.select_one('.cont-foot-wrap')))
        if not modified or modified >= START:
            for entry in board.select('.board-faq-list > li'):
                question = _text(entry.select_one('.ptit'))
                answer = entry.select_one('.faq-contents')
                if not question or answer is None or PRIVATE.search(question):
                    continue
                for node in answer.select(IGNORE):
                    node.decompose()
                if text := _body(answer).strip():
                    title = task.title or '신라대학교 FAQ'
                    rows.append(record(task, title, question + '\n' + text, modified, question))
        for a in board.select('a[href*="mode=view"]'):
            href, title = canonical(task.url, a['href']), _text(a)
            row = a.find_parent(['li', 'tr'])
            stamp = find_date(_text(row.select_one('.date, .pdate, time')) if row else '')
            if not stamp and row:
                stamp = find_date(_text(row))
            if stamp and row and 'isNotice' not in row.get('class', []):
                dates.append(stamp)
            year = ACADEMIC.search(title)
            if href and title and (not stamp or stamp >= START or year):
                post = Task(href, 'post', title, stamp, task.url)
                if not excluded_task(post) and not (row and row.select_one('img[alt*="비밀글"], img[alt*="비공개"]')):
                    items.append(post)
        current = int(dict(parse_qsl(urlsplit(task.url).query)).get('pg', '1'))
        if not dates or any(d >= START for d in dates):
            for a in page.select('a[href*="pg="]'):
                href = canonical(task.url, a['href'])
                query = dict(parse_qsl(urlsplit(href).query)) if href else {}
                if query.get('pg') == str(current + 1) and 'idx' not in query:
                    items.append(Task(href, 'list', task.title))
                    break
        items.extend(discovery)
        return rows, items, 'indexed' if rows else 'discovered' if items else 'empty_list'

    title = task.title or _text(page.select_one('h2, h3, h4')) or _text(soup.title).split('|')[0].strip()
    modified = find_date(_text(page.select_one('.cont-foot-wrap')))
    if modified and modified < START and not task.standing:
        return [], discovery, 'outside_dates'
    body = page.select_one('.contOutput, .cont.div-conts, .cont') or page
    files = list(attachment_tasks(task, body, title, modified))
    for node in body.select(IGNORE):
        node.decompose()
    results = [record(task, title, text, modified, f'{section} · {number}')
               for number, (section, text) in enumerate(_sections(body, title), 1)
               if text.strip() and not PRIVATE.search(section)]
    results.extend(table_records(task, body, title, modified))
    files.extend(discovery)
    return results, files, 'indexed' if results else 'discovered' if files else 'no_text'


def inspect_sitemap(task, content):
    root = ElementTree.fromstring(content)
    if root.tag.split('}')[-1] not in {'sitemapindex', 'urlset'}:
        return [], [], 'no_navigation'
    kind = 'sitemap' if root.tag.endswith('sitemapindex') else 'page'
    found = []
    for location in root.findall('./*/{*}loc'):
        if not location.text or not (url := canonical(task.url, location.text.strip())) or url == task.url:
            continue
        url_kind = 'file' if kind == 'page' and FILE.search(urlsplit(url).path) else kind
        child = Task(url, url_kind, parent=task.url)
        if not excluded_task(child):
            found.append(child)
    return [], found, 'discovered' if found else 'no_navigation'


def inspect_file(task, content, ocr=None):
    if task.published and task.published < START and not ACADEMIC.search(task.title):
        return [], [], 'outside_dates'
    if content.startswith(b'%PDF-'):
        rows, readable = [], 0
        with PDF_LOCK:
            doc = pymupdf.open(stream=content, filetype='pdf')
            pages = len(doc)
        try:
            ocr_deadline = monotonic() + 120
            for idx in range(1, pages + 1):
                with PDF_LOCK:
                    page = doc[idx - 1]
                    text = page.get_text(sort=True).strip()
                    image = None
                    if ocr and len(text) < 40 and monotonic() < ocr_deadline and page.get_image_info():
                        scale = min(155 / 72, 2200 / max(page.rect.width, page.rect.height))
                        image = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale)).tobytes('png')
                    del page
                recognized = ocr(image) if image else ''
                section = '공식 첨부 PDF · OCR' if recognized else '공식 첨부 PDF'
                body = recognized or text
                if re.search(r'[가-힣A-Za-z]{2}', body):
                    rows.append(record(task, task.title, body, task.published, section, idx))
                    readable += len(body) >= 40
            state = 'indexed' if rows and readable == pages else 'partial_text' if rows else 'needs_ocr'
        finally:
            with PDF_LOCK:
                doc.close()
        return rows, [], state
    if content.startswith(b'PK\x03\x04'):
        with ZipFile(BytesIO(content)) as doc:
            sheets = [entry for entry in doc.infolist() if re.fullmatch(r'xl/worksheets/sheet\d+\.xml', entry.filename)]
            if sheets:
                return inspect_spreadsheet(task, doc, sheets)
            members = [entry for entry in doc.infolist() if entry.filename == 'word/document.xml'
                       or re.fullmatch(r'Contents/section\d+\.xml|ppt/slides/slide\d+\.xml', entry.filename)]
            if sum(entry.file_size for entry in members) > 32 * 1024 * 1024:
                return [], [], 'too_large'
            rows = []
            for idx, entry in enumerate(sorted(members, key=lambda item: item.filename), 1):
                root = ElementTree.fromstring(doc.read(entry))
                lines = [''.join(child.text or '' for child in node.iter() if child.tag.split('}')[-1] == 't')
                         for node in root.iter() if node.tag.split('}')[-1] == 'p']
                if text := '\n'.join(line for line in lines if line.strip()):
                    rows.append(record(task, task.title, text, task.published, f'공식 첨부 문서 · {idx}'))
            return rows, [], 'indexed' if rows else 'unsupported_attachment'
    if content.startswith(b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1') and re.search(r'\.hwp\b', task.title, re.I):
        converter = shutil.which('hwp5txt')
        if converter:
            with TemporaryDirectory() as temporary:
                source = Path(temporary) / 'source.hwp'
                output = Path(temporary) / 'body.txt'
                source.write_bytes(content)
                try:
                    result = subprocess.run([converter, '--output', str(output), str(source)],
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
                except subprocess.TimeoutExpired:
                    return [], [], 'attachment_timeout'
                if result.returncode or not output.is_file():
                    return [], [], 'attachment_parse_error'
                if output.stat().st_size > 32 * 1024 * 1024:
                    return [], [], 'too_large'
                text = output.read_text(encoding='utf-8-sig').strip()
            if text:
                return [record(task, task.title, text, task.published, '공식 첨부 한글 문서')], [], 'indexed'
            return [], [], 'needs_ocr'
    if content.startswith((b'\x89PNG\r\n\x1a\n', b'\xff\xd8\xff')):
        if ocr and (text := ocr(content)):
            return [record(task, task.title, text, task.published, '공식 첨부 이미지 · OCR')], [], 'indexed'
        return [], [], 'needs_ocr'
    return [], [], 'unsupported_attachment'


def make_ocr(data_path):
    from PIL import Image, UnidentifiedImageError
    from tesserocr import PyTessBaseAPI

    slots = BoundedSemaphore(2)
    with PyTessBaseAPI(path=str(data_path), lang='kor+eng'):
        pass

    def recognize(image):
        try:
            with slots, Image.open(BytesIO(image)) as raster:
                if raster.width * raster.height > 24_000_000:
                    return ''
                raster.thumbnail((2200, 2200))
                with PyTessBaseAPI(path=str(data_path), lang='kor+eng') as engine:
                    engine.SetImage(raster.convert('RGB'))
                    if not engine.Recognize(timeout=20000):
                        return ''
                    text = engine.GetUTF8Text().strip()
                    return text if engine.MeanTextConf() >= 40 and len(re.findall(r'[가-힣A-Za-z]', text)) >= 20 else ''
        except (OSError, RuntimeError, UnidentifiedImageError, Image.DecompressionBombError):
            return ''

    return recognize


def inspect_spreadsheet(task, doc, sheets):
    names = set(doc.namelist())
    shared_path = 'xl/sharedStrings.xml'
    shared = doc.getinfo(shared_path) if shared_path in names else None
    if sum(sheet.file_size for sheet in sheets) + (shared.file_size if shared else 0) > 32 * 1024 * 1024:
        return [], [], 'too_large'
    strings = []
    if shared:
        root = ElementTree.fromstring(doc.read(shared))
        strings = [''.join(t.text or '' for t in item.findall('.//{*}t')) for item in root.findall('{*}si')]
    records = []
    for sheet in sheets:
        root = ElementTree.fromstring(doc.read(sheet))
        lines = []
        for row in root.findall('.//{*}row'):
            cells = []
            for cell in row.findall('{*}c'):
                value = cell.findtext('{*}v', '') or ''.join(t.text or '' for t in cell.findall('.//{*}t'))
                if cell.get('t') == 's':
                    value = strings[int(value)] if value.isdigit() and int(value) < len(strings) else ''
                cells.append(value)
            if any(cells):
                lines.append(' | '.join(cells))
        if lines:
            section = '공식 첨부 스프레드시트 · ' + Path(sheet.filename).stem
            records.append(record(task, task.title, '\n'.join(lines), task.published, section))
    return records, [], 'indexed' if records else 'no_text'


class Fetcher:
    def __init__(self, client, ocr=None, originals=None):
        self.client = client
        self.ocr = ocr
        self.originals = originals
        self.original_payloads = {}
        self.lock = Lock()
        self.slots = {}

    @lru_cache(maxsize=256)
    def robots(self, origin):
        response = self.client.get(origin + '/robots.txt', follow_redirects=False)
        if response.is_redirect or response.status_code in (401, 403):
            return None
        parser = RobotFileParser()
        if response.status_code == 404:
            parser.parse([])
        else:
            response.raise_for_status()
            parser.parse(response.text.splitlines())
        return parser

    def fetch(self, task):
        if status := excluded_task(task):
            return [], [], status
        try:
            official_request(httpx.Request('GET', task.url))
            parts = urlsplit(task.url)
            policy = self.robots(f'{parts.scheme}://{parts.netloc}')
            if not policy or not policy.can_fetch(AGENT, task.url):
                return [], [], 'robots_excluded'
            with self.lock:
                now = monotonic()
                slot = max(now, self.slots.get(parts.netloc, now))
                self.slots[parts.netloc] = slot + max(0.5, policy.crawl_delay(AGENT) or 0)
            sleep(max(0, slot - monotonic()))
            limit = 30 * 1024 * 1024 if task.kind == 'file' else 4 * 1024 * 1024
            with self.client.stream('GET', task.url, follow_redirects=False) as response:
                if response.is_redirect:
                    href = canonical(task.url, response.headers.get('location', ''))
                    if not href:
                        return [], [], 'restricted_redirect'
                    target = replace(task, url=href)
                    if excluded_task(target):
                        return [], [], 'restricted_redirect'
                    return [], [target] if href != task.url else [], 'redirect'
                response.raise_for_status()
                chunks = bytearray()
                for block in response.iter_bytes():
                    if len(chunks) + len(block) > limit:
                        return [], [], 'too_large'
                    chunks.extend(block)
            raw = bytes(chunks)
            if task.kind == 'file':
                result = inspect_file(task, raw, self.ocr)
            elif task.kind == 'sitemap':
                result = inspect_sitemap(task, raw)
            else:
                result = inspect_html(task, raw)
            if (self.originals is not None and result[0] and result[2] in {'indexed', 'partial_text'}
                    and not any(' 생략]' in row.text for row in result[0])):
                with self.lock:
                    self.original_payloads[task.url] = raw
            return result
        except httpx.HTTPStatusError as exc:
            return [], [], f'http_{exc.response.status_code}'
        except (httpx.HTTPError, ValueError, RuntimeError, OSError, ElementTree.ParseError, BadZipFile):
            return [], [], 'fetch_or_parse_error'


def source_areas(tasks, seeds):
    areas = {task.url: task.area for task in [*tasks, *seeds] if task.area}
    parents = {task.url: task.parent for task in tasks if task.parent}
    for url in parents:
        path = []
        candidate = url
        while candidate in parents and candidate not in areas and candidate not in path:
            path.append(candidate)
            candidate = parents[candidate]
        if candidate in areas:
            areas.update(dict.fromkeys(path, areas[candidate]))
    return areas


def preserve_revision(db, originals, url, raw, rows):
    snapshot = [{k: v for k, v in asdict(row).items() if k != 'checked_at'} for row in rows]
    data = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    evidence_hash = sha256(data.encode()).hexdigest()
    if db.execute('SELECT 1 FROM source_snapshots WHERE url=? AND evidence_hash=?', (url, evidence_hash)).fetchone():
        return []
    digest = sha256(raw).hexdigest()
    path = originals / digest[:2] / (digest + '.gz')
    try:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix('.tmp')
            temporary.write_bytes(gzip.compress(raw, compresslevel=3, mtime=0))
            temporary.replace(path)
    except OSError:
        print('Could not preserve public source original', flush=True)
        return []
    db.execute('INSERT INTO source_snapshots VALUES (?,?,?,?,?)', (url, evidence_hash, digest, checked_on(), data))
    old = db.execute('SELECT digest FROM source_snapshots WHERE url=? ORDER BY rowid DESC LIMIT -1 OFFSET 24', (url,)).fetchall()
    db.execute(
        '''DELETE FROM source_snapshots WHERE rowid IN (
               SELECT rowid FROM source_snapshots WHERE url=? ORDER BY rowid DESC LIMIT -1 OFFSET 24)''', (url,)
    )
    return [key for key, in old]


def collection_budgets(limit):
    counts = {lane: limit * weight // 100 for lane, weight in LANE_WEIGHTS.items()}
    fractions = sorted(LANE_WEIGHTS, key=lambda lane: -(limit * LANE_WEIGHTS[lane] % 100))
    for lane in fractions[:limit - sum(counts.values())]:
        counts[lane] += 1
    return counts


def collection_lane(task, status, can_ocr, can_hwp, current_year):
    if ((can_ocr and (status == 'needs_ocr' or status == 'partial_text' and task.kind == 'file'))
            or (can_hwp and status == 'unsupported_attachment' and '.hwp' in task.title.lower())):
        return 'ocr'
    if status is not None:
        return ''
    if can_ocr and task.kind == 'file' and re.search(r'\.(?:jpe?g|png)(?:\b|$)', task.url, re.I):
        return 'ocr'
    year = effective_period(task.title)[0] or (int(task.published[:4]) if task.published else None)
    if (year and year < current_year) or task.kind == 'list':
        return 'historical'
    return 'current'


def balanced_batches(db, limit, ocr, areas, priorities):
    budgets = collection_budgets(limit)
    spent = Counter()
    cursors = dict(db.execute('SELECT lane,area FROM collection_rotation'))
    current_year = int(checked_on()[:4])
    can_hwp = bool(shutil.which('hwp5txt'))
    while sum(spent.values()) < limit:
        groups = defaultdict(lambda: defaultdict(deque))
        candidates = [
            (Task(**json.loads(stored)), status, handled, refresh, priority)
            for stored, status, handled, refresh, priority in db.execute(
                """SELECT q.task,CASE WHEN r.url IS NULL THEN q.status END,b.url IS NOT NULL,
                          r.url IS NOT NULL,q.priority
                   FROM queue q LEFT JOIN collection_checks c ON q.url=c.url
                   LEFT JOIN document_backfill b ON q.url=b.url
                   LEFT JOIN navigation_refresh r ON q.url=r.url
                   WHERE r.url IS NOT NULL OR q.status IS NULL
                      OR q.status IN ('needs_ocr','partial_text','unsupported_attachment')
                   ORDER BY c.checked_at IS NOT NULL,q.priority,c.checked_at,q.rowid"""
            )
        ]
        candidates.sort(key=lambda item: (item[4] >= 0, item[3],
                                           -max(priorities.get(item[0].url, 0),
                                                priorities.get(item[0].parent, 0))))
        unprocessed_routes = set()
        for task, status, handled, refresh, priority in candidates:
            if handled and status is not None:
                continue
            if lane := collection_lane(task, status, bool(ocr), can_hwp, current_year):
                area = areas.get(task.url) or areas.get(task.parent) or task.area or '미분류'
                groups[lane][area].append(replace(task, area=area))
                if priority < 0 and status is None and not refresh:
                    unprocessed_routes.add(task.url)
        batch = []
        while len(batch) < 12 and sum(spent.values()) < limit:
            available = [lane for lane in LANE_WEIGHTS if any(groups[lane].values())]
            lanes = [lane for lane in available if spent[lane] < budgets[lane]] or available
            if not lanes:
                break
            lane = min(lanes, key=lambda key: spent[key] / LANE_WEIGHTS[key])
            available_areas = sorted(area for area, tasks in groups[lane].items() if tasks)
            catalog_areas = [area for area in available_areas if groups[lane][area][0].url in unprocessed_routes]
            available_areas = catalog_areas or available_areas
            area = next((key for key in available_areas if key > cursors.get(lane, '')), available_areas[0])
            cursors[lane] = area
            batch.append((lane, groups[lane][area].popleft()))
            spent[lane] += 1
        if not batch:
            break
        yield batch, cursors
    print(json.dumps({'budget': budgets, 'attempted': spent}, ensure_ascii=False), flush=True)


def crawl(db, limit, retry=False, refresh_navigation=False, retry_documents=False, ocr=None, document_backfill=0,
          *, balanced=False, originals=None, coverage_report=None):
    db.execute('CREATE TABLE IF NOT EXISTS queue (url TEXT PRIMARY KEY, priority INT, task TEXT, status TEXT, records TEXT)')
    registered = catalog_seeds()
    entries = list(registered)
    entries.extend(historical_seeds())
    priorities, remediation = coverage_priorities(coverage_report) if balanced else ({}, [])
    known = {task.url for task in entries}
    entries.extend(task for task in remediation if task.url not in known)
    for code, label in {'anotice': '학사공지', 'gnotice': '일반공지', 'scnotice': '장학공지',
                        'class0102': '전공교육과정', 'classbd': '수강편람', 'bulletin': '대학요람',
                        'opendata3': '사전정보공개'}.items():
        entries.append(Task(MAIN + '?pCode=' + code, 'page', label))
    for host, path in [('ipsi', 'ipsi'), ('grad', 'grad'), ('global', 'global'), ('support', 'support'),
                       ('ctl', 'ctl'), ('computer', 'computer2016'), ('sanhak', 'sanhak')]:
        entries.append(Task(f'https://{host}.silla.ac.kr/{path}/index.php?pCode=sitemap', 'map', host))

    def enqueue(tasks):
        if balanced:
            tasks = [replace(task, area=areas.get(task.url) or task.area or areas.get(task.parent, '')) for task in tasks]
            areas.update((task.url, task.area) for task in tasks if task.area)
        db.executemany('INSERT OR IGNORE INTO queue VALUES (?,?,?,NULL,NULL)',
                       ((t.url, 1 if t.kind == 'file' and ACADEMIC.search(t.title) else KINDS[t.kind],
                         json.dumps(asdict(t), ensure_ascii=False)) for t in tasks if not excluded_task(t)))

    areas = source_areas([Task(**json.loads(raw)) for raw, in db.execute('SELECT task FROM queue')], entries) if balanced else {}
    with db:
        if balanced:
            db.execute('CREATE TEMP TABLE IF NOT EXISTS navigation_refresh (url TEXT PRIMARY KEY)')
            db.execute('DELETE FROM navigation_refresh')
            db.execute('CREATE TABLE IF NOT EXISTS collection_checks (url TEXT PRIMARY KEY, checked_at TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS collection_rotation (lane TEXT PRIMARY KEY, area TEXT NOT NULL)')
            db.execute('''CREATE TABLE IF NOT EXISTS source_snapshots
                          (url TEXT,evidence_hash TEXT,digest TEXT,checked_at TEXT,records TEXT,
                           PRIMARY KEY (url,evidence_hash))''')
            db.execute('CREATE INDEX IF NOT EXISTS snapshot_objects ON source_snapshots(digest)')
            db.execute('CREATE TABLE IF NOT EXISTS document_backfill (url TEXT PRIMARY KEY)')
        enqueue(entries)
        db.executemany(
            "UPDATE queue SET status=NULL, priority=?, task=? WHERE url=? "
            "AND (json_extract(task,'$.kind') != ? OR coalesce(json_extract(task,'$.standing'),0) != ?) "
            "AND coalesce(status,'') NOT IN ('robots_excluded','http_401','http_403','restricted_page')",
            ((KINDS[t.kind], json.dumps(asdict(t), ensure_ascii=False), t.url, t.kind, t.standing) for t in registered
             if t.kind == 'directory' or t.standing),
        )
        if refresh_navigation:
            navigation = ("json_extract(task,'$.kind') IN ('map','directory','sitemap','page','list') "
                          "AND status NOT IN ('robots_excluded','restricted_page','restricted_redirect','http_401','http_403')")
            if balanced:
                db.execute("INSERT INTO navigation_refresh SELECT url FROM queue WHERE " + navigation)
            else:
                db.execute("UPDATE queue SET status=NULL WHERE " + navigation)
            if balanced:
                db.executemany(
                    "UPDATE queue SET status=NULL WHERE url=? "
                    "AND status NOT IN ('robots_excluded','restricted_page','restricted_redirect','http_401','http_403') "
                    "AND NOT EXISTS (SELECT 1 FROM collection_checks c WHERE c.url=queue.url)",
                    ((task.url,) for task in entries if task.kind in {'post', 'file'}),
                )
        db.execute("UPDATE queue SET priority=1 WHERE status IS NULL AND json_extract(task,'$.kind')='file' "
                   "AND json_extract(task,'$.title') LIKE '%입학자%교육과정%'")
        if retry:
            matches = ','.join('?' for _ in RETRY_STATUSES)
            db.execute(f'UPDATE queue SET status=NULL WHERE status IN ({matches})', RETRY_STATUSES)
        if retry_documents:
            db.execute("UPDATE queue SET status=NULL WHERE status IN ('unsupported_attachment','attachment_timeout') "
                       "AND (lower(json_extract(task,'$.title')) LIKE '%.hwp%' "
                       "OR lower(json_extract(task,'$.title')) LIKE '%.xlsx%')")
            if ocr:
                db.execute("UPDATE queue SET status=NULL WHERE status='needs_ocr' OR "
                           "(status='unsupported_attachment' AND (lower(json_extract(task,'$.title')) LIKE '%.jpg%' "
                           "OR lower(json_extract(task,'$.title')) LIKE '%.png%'))")
        if document_backfill and not balanced:
            db.execute("CREATE TABLE IF NOT EXISTS document_backfill (url TEXT PRIMARY KEY)")
            candidates = db.execute("""
                SELECT q.url FROM queue q LEFT JOIN document_backfill done ON q.url=done.url
                WHERE done.url IS NULL AND (
                    (? AND (q.status='needs_ocr' OR
                        (q.status='partial_text' AND json_extract(q.task,'$.kind')='file')))
                    OR (q.status='unsupported_attachment' AND lower(json_extract(q.task,'$.title')) LIKE '%.hwp%')
                )
                ORDER BY q.priority,q.rowid LIMIT ?
            """, (bool(ocr), document_backfill)).fetchall()
            db.executemany("INSERT INTO document_backfill VALUES (?)", candidates)
            db.executemany("UPDATE queue SET priority=0,status=NULL WHERE url=?", candidates)
        db.executemany('UPDATE queue SET priority=-1 WHERE status IS NULL AND url=?',
                       ((t.url,) for t in registered))
    with httpx.Client(timeout=15, headers={'User-Agent': AGENT}, event_hooks={'request': [official_request]},
                      limits=httpx.Limits(max_connections=12), trust_env=False) as client, ThreadPoolExecutor(12) as pool:
        fetcher = Fetcher(client, ocr, originals)
        batches = balanced_batches(db, limit, ocr, areas, priorities) if balanced else (
            ([('', Task(**json.loads(row[0]))) for row in db.execute(
                'SELECT task FROM queue WHERE status IS NULL ORDER BY priority, rowid LIMIT ?', (min(12, limit-offset),))], {})
            for offset in range(0, limit, 12)
        )
        total = 0
        for picked, cursors in batches:
            batch = [task for _, task in picked]
            if not batch:
                break
            old_objects = set()
            with db:
                for (lane, task), (rows, more, status) in zip(picked, pool.map(fetcher.fetch, batch), strict=True):
                    enqueue(more)
                    if balanced:
                        db.execute('DELETE FROM navigation_refresh WHERE url=?', (task.url,))
                        db.execute('INSERT OR REPLACE INTO collection_checks VALUES (?,?)', (task.url, checked_on()))
                        if lane == 'ocr' and status not in RETRY_STATUSES:
                            db.execute('INSERT OR IGNORE INTO document_backfill VALUES (?)', (task.url,))
                        if raw := fetcher.original_payloads.pop(task.url, None):
                            old_objects.update(preserve_revision(db, originals, task.url, raw, rows))
                    if lane == 'ocr' and status == 'needs_ocr' and not rows and db.execute(
                        "SELECT status FROM queue WHERE url=?", (task.url,)
                    ).fetchone()[0] == 'partial_text':
                        status = 'partial_text'
                    if not rows and status in (*RETRY_STATUSES, 'partial_text'):
                        db.execute('UPDATE queue SET status=? WHERE url=?', (status, task.url))
                    else:
                        db.execute('UPDATE queue SET status=?, records=? WHERE url=?',
                                   (status, json.dumps([asdict(row) for row in rows], ensure_ascii=False), task.url))
                if cursors:
                    db.executemany('INSERT OR REPLACE INTO collection_rotation VALUES (?,?)', cursors.items())
            for digest in old_objects:
                if (re.fullmatch(r'[a-f0-9]{64}', digest)
                        and not db.execute('SELECT 1 FROM source_snapshots WHERE digest=?', (digest,)).fetchone()):
                    (originals / digest[:2] / (digest + '.gz')).unlink(missing_ok=True)
            if total // 120 < (total + len(batch)) // 120 or not total:
                print(f'{total + len(batch)} tasks processed', flush=True)
            total += len(batch)


def historical_versions(url, current, archived):
    def scope(row):
        return row.get("effective_year"), row.get("semester"), row.get("admission_year")

    used = {scope(row) for row in current}
    for digest, checked, data in archived:
        preserved = set()
        for row in json.loads(data):
            period = scope(row)
            year = period[0] or period[2]
            if (year is None or year < 2021 or period in used
                    or row.get("url", url).split("#", 1)[0] != url):
                continue
            preserved.add(period)
            yield {**row, "id": row["id"] + "-v-" + digest[:12], "checked_at": checked,
                   "section": f'{row["section"]} · 보존판 확인일 {checked}'}
        used.update(preserved)


def export(db, path):
    db.execute('BEGIN')
    coverage, records = [], {}
    pending = [(Task(**json.loads(stored)), status, data)
               for stored, status, data in db.execute('SELECT task,status,records FROM queue ORDER BY url')]
    areas = source_areas([task for task, _, _ in pending], catalog_seeds())
    has_checks = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='collection_checks'").fetchone()
    last_checked = dict(db.execute('SELECT url,checked_at FROM collection_checks')) if has_checks else {}
    snapshots = defaultdict(list)
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_snapshots'").fetchone():
        for url, digest, checked, saved in db.execute("""
            SELECT url,evidence_hash,checked_at,records FROM source_snapshots
            WHERE url IN (SELECT url FROM source_snapshots GROUP BY url HAVING count(*)>1)
            ORDER BY rowid DESC
        """):
            snapshots[url].append((digest, checked, saved))
    for task, status, data in pending:
        exclusion = excluded_task(task)
        usable_status = status in (None, 'indexed', 'partial_text', *RETRY_STATUSES)
        rows = json.loads(data or '[]') if usable_status and not exclusion else []
        rows = [row for row in rows
                if not excluded_task(replace(task, url=row.get('url', task.url), title=row.get('title') or task.title))]
        records.update((row['id'], row) for row in rows)
        if rows and status in ('indexed', 'partial_text'):
            records.update((row['id'], row) for row in historical_versions(task.url, rows, snapshots[task.url]))
        item = {'url': task.url, 'entity': '수집 제외' if exclusion else task.title,
                'status': exclusion or status or ('pending_refresh' if rows else 'queued'),
                'records': len(rows), 'kind': task.kind}
        if area := areas.get(task.url):
            item['area'] = area
        if task.parent:
            item['parent'] = task.parent
        if stamp := last_checked.get(task.url):
            item['checked_at'] = stamp
        periods = {(row.get('effective_year'), row.get('semester')) for row in rows if row.get('effective_year')}
        year, term = next(iter(periods)) if len(periods) == 1 else (None, None)
        if not periods:
            year, term = effective_period(task.title)
        if year:
            item['period_year'] = year
        if term:
            item['academic_term'] = term
        coverage.append(item)
    queued = db.execute('SELECT count(*) FROM queue WHERE status IS NULL').fetchone()[0]
    payload = {'since': START, 'queued': queued, 'coverage': coverage, 'records': list(records.values())}
    if path:
        path.parent.mkdir(parents=True, exist_ok=True)
        pending = path.with_suffix('.tmp')
        pending.write_text(json.dumps(payload, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
        pending.replace(path)
    print(json.dumps({'records': len(records), 'queued': queued, 'status': Counter(r['status'] for r in coverage)}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--queue', type=Path, default=ROOT / '.cache' / 'archive' / 'queue.sqlite3')
    parser.add_argument('--limit', type=int, default=4000)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--retry', action='store_true')
    parser.add_argument('--retry-documents', action='store_true')
    parser.add_argument('--document-backfill', type=int, default=0)
    parser.add_argument('--ocr-data', type=Path)
    parser.add_argument('--refresh-navigation', action='store_true')
    parser.add_argument('--balanced', action='store_true')
    parser.add_argument('--coverage-report', type=Path)
    parser.add_argument('--export-only', action='store_true')
    args = parser.parse_args()
    args.queue.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(args.queue)) as db:
        if not args.export_only:
            db.execute('PRAGMA journal_mode=WAL')
            ocr = make_ocr(args.ocr_data.resolve()) if args.ocr_data else None
            crawl(db, args.limit, args.retry, args.refresh_navigation, args.retry_documents, ocr,
                  max(0, min(args.limit, args.document_backfill)), balanced=args.balanced,
                  originals=args.queue.parent / 'originals' if args.balanced else None,
                  coverage_report=args.coverage_report)
        export(db, args.output)


if __name__ == '__main__':
    main()
