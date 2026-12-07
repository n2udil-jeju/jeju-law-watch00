"""제주특별법 공개 입법동향 수집: 공식 API만 이용하고 미확인 사항은 미확인으로 표시.

기본: 22대 의원발의법률안 + 국회 제안이유 및 주요내용.
보완(조회 가능한 경우): 국회 TVBPMBILL11 단계별 심사일, BILLJUDGECONF 상임위 회의.
정부안·위원회안 전체포괄 및 법률-개별의안 공포 연결은 아직 완전 검증되지 않음.
"""
from __future__ import annotations

import concurrent.futures
import hashlib
from html import unescape
from html.parser import HTMLParser
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from zoneinfo import ZoneInfo

from alternatives import (normalize_integrated_row, merge_integrated_bills,
                          link_by_explicit_reference, is_alternative, absorbed, as_references, REFERENCE_KEYS)

PATH = Path(__file__).resolve().parents[1] / "site" / "data" / "monitor.json"
TITLE = "제주특별자치도 설치 및 국제자유도시 조성을 위한 특별법"
KST = ZoneInfo("Asia/Seoul")
ALT_MARKERS = ("대안반영폐기", "수정안반영폐기", "대안 반영 폐기", "수정안 반영 폐기")
END_MARKERS = ALT_MARKERS + ("임기만료폐기", "철회", "부결", "폐기", "불부의")
LINK_PATH = PATH.parent / "verified_alternatives.json"
OFFICIAL_HOSTS = {"likms.assembly.go.kr", "open.assembly.go.kr", "www.law.go.kr", "law.go.kr", "www.assembly.go.kr", "opinion.lawmaking.go.kr"}
SCHEDULE_URL = "https://www.assembly.go.kr/portal/main/main.do#anchor7"
SCHEDULE_CODES = (("nttmdfdcaakvibdar", "위원회 전체회의"), ("nrkqqbvfanfybishu", "법안심사소위원회"))
ASSEMBLY_UNIT_CD = '100022'  # 국회 위원회 일정 API의 제22대 국회 필수 대수코드
BILL_DETAIL_BASE = "https://likms.assembly.go.kr/bill/bi/billDetailPage.do"
BILL_DETAIL_PATHS = {"/bill/bi/billDetailPage.do", "/bill/billDetail.do"}


def valid_bill_id(value):
    """의안번호(BILL_NO)가 아닌 국회 내부의안ID(BILL_ID)만 사용."""
    return bool(re.fullmatch(r"(?:PRC_[A-Za-z0-9]{12,64}|[0-9]{4,15})", str(value or "")))


def detail_link(bill_id, api_link=""):
    """국회 개별 의안 상세페이지로 연결되는 URL만 반환한다.

    메인 URL을 반환하거나 의안번호로 BILL_ID를 추정하지 않는다.
    """
    raw = str(api_link or "").strip()
    try:
        parts = urlparse(raw)
        id_in_url = parse_qs(parts.query).get("billId", [""])[0]
        if (parts.scheme == "https" and parts.netloc == "likms.assembly.go.kr"
                and parts.path in BILL_DETAIL_PATHS and valid_bill_id(id_in_url)
                and (not valid_bill_id(bill_id) or id_in_url == str(bill_id))):
            return raw
    except ValueError:
        pass
    if valid_bill_id(bill_id):
        return BILL_DETAIL_BASE + "?" + urllib.parse.urlencode({"billId": str(bill_id)})
    return ""




def now():
    return datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")


def request(url, params):
    qs = urllib.parse.urlencode(params)
    req = urllib.request.Request(url + "?" + qs, headers={"User-Agent": "JejuLawWatch/0.2 (public legal data aggregator)"})
    with urllib.request.urlopen(req, timeout=12) as res:
        return res.read(4_000_000)


def parse_assembly(data, code="nzmimeepazxkubdpn"):
    obj = json.loads(data.decode("utf-8-sig"))
    items = obj.get(code)
    if not isinstance(items, list):
        raise ValueError("국회 API 응답에 데이터셋 없음: " + code)
    head = next((x['head'] for x in items if isinstance(x, dict) and 'head' in x), None)
    rows = next((x['row'] for x in items if isinstance(x, dict) and 'row' in x), [])
    if head is None:
        raise ValueError("국회 API 헤더 없음: " + code)
    result = next((x['RESULT'] for x in head if isinstance(x, dict) and 'RESULT' in x), None)
    if result and result.get('CODE') not in ('INFO-000', 'INFO-200'):
        raise ValueError(str(result.get('CODE')) + ' ' + str(result.get('MESSAGE', '')))
    meta = head[0] if head and isinstance(head[0], dict) else {}
    if not isinstance(rows, list):
        raise ValueError("국회 API row 형식 오류")
    return int(meta.get('list_total_count', len(rows))), rows


def assembly_query(key, code, parameters, max_results=100):
    params = {"KEY": key, "Type": "json", "pIndex": 1, "pSize": min(max_results, 100), **parameters}
    total, rows = parse_assembly(request('https://open.assembly.go.kr/portal/openapi/' + code, params), code)
    if total > max_results:
        raise ValueError('조회 범위 초과: ' + code)
    for i in range(2, (total - 1) // params['pSize'] + 2):
        params['pIndex'] = i
        _, more = parse_assembly(request('https://open.assembly.go.kr/portal/openapi/' + code, params), code)
        rows.extend(more)
    return rows


def get_assembly(key):
    rows = assembly_query(key, 'nzmimeepazxkubdpn', {'AGE': 22, 'BILL_NAME': TITLE}, 1000)
    if not rows:
        raise ValueError('국회 API 검색결과 0건. 검색조건 또는 승인 여부 확인 필요')
    items = []
    for row in rows:
        title = str(row.get('BILL_NAME') or '')
        if '제주특별자치도' not in title or '특별법' not in title:
            continue
        no = str(row.get('BILL_NO') or '').strip()
        if not no:
            continue
        bill_id = str(row.get('BILL_ID') or '').strip()
        link = detail_link(bill_id, row.get('DETAIL_LINK') or row.get('LINK_URL'))
        items.append({'number': no, 'bill_id': bill_id, 'title': title,
            'proposer': str(row.get('PROPOSER') or row.get('RST_PROPOSER') or ''),
            'date': str(row.get('PROPOSE_DT') or ''),
            'status': str(row.get('PROC_RESULT') or '미처리'),
            'committee': str(row.get('COMMITTEE') or ''), 'url': link})
    if not items:
        raise ValueError('국회 검색 응답에서 제주특별법 의안을 찾지 못함')
    return sorted({b['number']: b for b in items}.values(), key=lambda b: (b['date'], b['number']), reverse=True)


def get_integrated_assembly(key):
    """의원·정부·위원장안 통합 검색. API 항목 미지원이면 메인 수집으로 대체."""
    rows = assembly_query(key, 'TVBPMBILL11', {'AGE': 22, 'BILL_NAME': TITLE}, 2500)
    output = [normalize_integrated_row(x, detail_link) for x in rows]
    return [x for x in output if x is not None]


def date_value(row, *keys):
    for key in keys:
        val = row.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return ''


def meeting_identity(meeting):
    """동일 의안의 동일 회의 기록을 식별. 처리결과는 키에 넣지 않아 결과 갱신을 감지한다."""
    fields = ('committee_type', 'date', 'name')
    return '|'.join(' '.join(str(meeting.get(k) or '').split()) for k in fields)


def known_meeting_result(meeting):
    """결과가 실제 공개된 경우에만 심사결과 알림을 허용."""
    result = str(meeting.get('result') or '').strip()
    return bool(result and result not in ('결과 확인 필요', '미확인', '-', '없음', ''))


def grouped_meetings(meetings):
    """같은 회의의 상정·제안설명·축조심사·의결 등을 결과 집합으로 비교."""
    groups = {}
    for m in meetings:
        key = meeting_identity(m)
        if not normalize_date(m.get('date')) or not m.get('name'):
            continue
        group = groups.setdefault(key, {'meeting': m, 'results': set()})
        if known_meeting_result(m):
            group['results'].add(' '.join(str(m['result']).split()))
    return groups


def meeting_changes(before, after, bill, ts):
    """결과 순서·중복·기존 결과 누락은 새 심사로 간주하지 않음."""
    if not before.get('meetings_ok') or not after.get('meetings_ok'):
        return []
    old = grouped_meetings(before.get('meetings', []))
    new = grouped_meetings(after.get('meetings', []))
    changes = []
    for key, current in new.items():
        m = current['meeting']
        prior = old.get(key)
        added = current['results'] - (prior['results'] if prior else set())
        if prior is not None and not added:
            continue
        event_date = normalize_date(m.get('date'))
        age = (datetime.strptime(ts[:10], '%Y-%m-%d') - datetime.strptime(event_date, '%Y-%m-%d')).days
        recent = 0 <= age < 7
        kind = ('기존 회의기록 편입' if not recent else
                '심사결과 신규 확인' if added else '회의기록 신규 확인')
        result = ' / '.join(sorted(added)) if added else '심사결과 미확인'
        changes.append({'kind': kind, 'number': bill['number'], 'title': bill['title'],
                        'meeting_key': key, 'event_date': event_date, 'new_eligible': recent,
                        'message': f"{event_date} · {m.get('committee_type') or '위원회'} · {m['name']} · {result}",
                        'detected': ts, 'url': m.get('url') or bill.get('url') or ''})
    return changes


def repair_event_history(old_events, bills, old_bills):
    """동일 회의에 공존하는 두 절차를 A→B 변경으로 기록한 이력만 활성 목록에서 제외.
    공식 의안·회의 데이터는 삭제하지 않고 제외한 이벤트도 별도 보관.
    """
    groups = {}
    for bill in list(old_bills) + list(bills):
        for key, group in grouped_meetings(bill.get('meetings', [])).items():
            groups.setdefault((str(bill.get('number')), key), set()).update(group['results'])
    retained, invalid = [], []
    for original in old_events:
        event = dict(original)
        kind = event.get('kind', '')
        if kind == '심사결과 변경':
            values = event.get('message', '').rsplit(' · ', 1)[-1].split(' → ')
            results = groups.get((str(event.get('number')), event.get('meeting_key')), set())
            if len(values) == 2 and values[0] != values[1] and all(' '.join(v.split()) in results for v in values):
                invalid.append({**event, 'invalid_reason': '동일 회의의 병존 심사 절차를 변경으로 오인'})
                continue
        if kind in ('위원회 일정 신규', '위원회 일정 변경'):
            # 일반 위원회 일정은 개별 의안의 변경이 아님.
            event['related_bill_numbers'] = []
            event['confirmed_bill_numbers'] = []
        if kind in ('기존 회의기록 편입', '기존 의안 편입'):
            event['new_eligible'] = False
        if kind in ('심사결과 변경', '심사결과 신규 확인', '회의기록 신규 확인', '회의정보 변경', '기존 회의기록 편입'):
            day = normalize_date(str(event.get('meeting_key') or '').split('|')[1]) if '|' in str(event.get('meeting_key') or '') else normalize_date(str(event.get('message') or '')[:10])
            if day:
                event['event_date'] = day
                detected = normalize_date(event.get('detected'))
                if detected:
                    age = (datetime.strptime(detected, '%Y-%m-%d') - datetime.strptime(day, '%Y-%m-%d')).days
                    if not 0 <= age < 7:
                        event['new_eligible'] = False
        retained.append(event)
    return retained, invalid


def normalize_meetings(rows, committee):
    """의안별 공식 회의 기록만 표시. 회의 이름에서 의결을 추측하지 않는다."""
    meetings = []
    for row in rows:
        date = date_value(row, 'CONF_DATE', 'CONF_DT', 'MEETING_DATE', 'MTG_DT', 'JRCMIT_CONF_DT', 'LWCMIT_CONF_DT', 'LWCMT_CONF_DT')
        name = date_value(row, 'CONF_NAME', 'CONF_NM', 'CLASS_NAME', 'TITLE', 'SUB_NAME', 'JRCMIT_CONF_NM', 'LWCMIT_CONF_NM', 'LWCMT_CONF_NM')
        result = date_value(row, 'CONF_RSLT', 'PROC_RESULT', 'JUDGE_RESULT', 'RSLT', 'JRCMIT_CONF_RSLT', 'LWCMIT_CONF_RSLT', 'LWCMT_CONF_RSLT')
        if not date and not name:
            continue
        label = committee
        if ('소위원회' in name or '법안소위' in name or '법안심사소위' in name) and committee == '소관위원회':
            label = '법안심사소위원회'
        raw_url = date_value(row, 'DETAIL_LINK', 'CONF_LINK', 'CONF_URL', 'LINK_URL')
        meetings.append({'committee_type': label, 'date': date, 'name': name or '회의 정보',
                         'result': result or '결과 확인 필요',
                         'url': raw_url if official_evidence(raw_url) else ''})
    return meetings[-30:]


def get_details(key, bill):
    """개별 상세 API는 서비스별 반환 형식·승인 범위에 따라 일부만 동작할 수 있음."""
    result = {'number': bill['number'], 'details_ok': False, 'meetings_ok': False}
    try:
        rows = assembly_query(key, 'TVBPMBILL11', {'AGE': 22, 'BILL_NO': bill['number']}, 100)
        matching = [x for x in rows if str(x.get('BILL_NO') or '') == bill['number']]
        if matching:
            row = matching[0]
            result['details'] = {key: date_value(row, key) for key in (
                'COMMITTEE_DT', 'CMT_PRESENT_DT', 'CMT_PROC_DT', 'CMT_PROC_RESULT_CD',
                'LAW_SUBMIT_DT', 'LAW_PRESENT_DT', 'LAW_PROC_DT', 'LAW_PROC_RESULT_CD',
                'PROC_DT', 'PROC_RESULT_CD', 'CURR_COMMITTEE', 'GOV_SUBMIT_DT',
                'PROMULGATION_DT', 'PROMUL_DT', 'PROM_DT')}
            result['details_ok'] = True
    except (ValueError, OSError, TimeoutError, json.JSONDecodeError) as exc:
        result['details_error'] = type(exc).__name__

    all_meetings = []
    observed = False
    if bill.get('bill_id'):
        for code, label in [('BILLJUDGECONF', '소관위원회'), ('BILLLWJUDGECONF', '법제사법위원회')]:
            try:
                rows = assembly_query(key, code, {'BILL_ID': bill['bill_id']}, 100)
                matching = [r for r in rows if not (r.get('BILL_ID') or r.get('BILL_NO')) or
                            str(r.get('BILL_ID') or '') == str(bill.get('bill_id') or '') or
                            str(r.get('BILL_NO') or '') == bill['number']]
                all_meetings.extend(normalize_meetings(matching, label))
                observed = True
            except (ValueError, OSError, TimeoutError, json.JSONDecodeError) as exc:
                result[code + '_error'] = type(exc).__name__
    try:
        rows = assembly_query(key, 'TVBPMCONFINFO', {'AGE': 22, 'BILL_NO': bill['number']}, 100)
        # BILL_NO가 없는 행은 다른 의안의 기록일 수 있으므로 무조건 해당 의안으로 추정하지 않는다.
        only_this_bill = [row for row in rows if str(row.get('BILL_NO') or '') == bill['number'] or
                          (bill.get('bill_id') and str(row.get('BILL_ID') or '') == str(bill['bill_id']))]
        all_meetings.extend(normalize_meetings(only_this_bill, '법안심사소위원회'))
        observed = True
    except (ValueError, OSError, TimeoutError, json.JSONDecodeError) as exc:
        result['subcommittee_error'] = type(exc).__name__
    if observed:
        result['meetings'] = sorted({(m['committee_type'], m['date'], m['name'], m['result']): m for m in all_meetings}.values(),
                                    key=lambda m: (m['date'], m['name']))[-30:]
        result['meetings_ok'] = True
    return result


def official_evidence(url):
    """검증된 대안 관계는 국회·법제처 공식 자료 출처만 허용한다."""
    try:
        u = urlparse(str(url or ''))
        return u.scheme == 'https' and u.hostname in OFFICIAL_HOSTS
    except ValueError:
        return False


def official_alternative_url(no):
    return f"https://opinion.lawmaking.go.kr/gcom/nsmLmSts/out/{no}/detailRP"


class _GovPageText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ('script', 'style') and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data.strip())


def parse_official_alternative_page(raw, number):
    """법제처 공식 의안 진행화면에서 *해당 의안*의 공포 항목만 추출.

    자동 수집 실패 시 기존 공포 사실을 지우지 않으며, 비슷한 법안명으로 공포를 추론하지 않음.
    """
    html = raw.decode('utf-8-sig', errors='replace') if isinstance(raw, bytes) else str(raw)
    parser = _GovPageText()
    parser.feed(html)
    text = ' '.join(x for x in parser.parts if x)
    expected = r'(?:제\s*)?' + re.escape(str(number)) + r'(?:\s*호)?'
    if not re.search(expected, text) or '제주특별자치도' not in text:
        raise ValueError('공식 페이지 의안번호 또는 의안명 불일치')
    def extract(label, pattern, default=''):
        found = re.search(re.escape(label) + r'\s*[:：]?\s*' + pattern, text)
        return found.group(1) if found else default
    date_pattern = r'((?:19|20)\d{2}\s*[.\-]\s*\d{1,2}\s*[.\-]\s*\d{1,2})'
    published = extract('공포일자', date_pattern)
    no = extract('공포번호', r'(?:법률\s*)?(?:제\s*)?(\d{4,7})\s*(?:호)?')
    def standard_date(value):
        if not value:
            return ''
        nums = re.findall(r'\d+', value)
        return f'{int(nums[0]):04d}-{int(nums[1]):02d}-{int(nums[2]):02d}' if len(nums)==3 else ''
    return {'promulgation_date': standard_date(published), 'law_number': no,
            'gov_transfer_date': standard_date(extract('정부이송일', date_pattern)),
            'evidence_url': official_alternative_url(number)}


def refresh_verified_alternatives(mappings, fetch=None):
    """이미 공식 확인된 위원회 대안의 후속 처리·공포를 공식 공개자료로 재확인.

    운영 서버에서 페이지가 차단/미갱신된 경우에도 검증된 과거 사실은 보존.
    새 원안·대안 간 연결관계의 자동 발견은 별도 수집기능이 필요함.
    """
    if fetch is None:
        fetch = lambda url: urllib.request.urlopen(
            urllib.request.Request(url, headers={'User-Agent':'Mozilla/5.0 (compatible; JejuLawWatch/0.6)'}), timeout=12).read(2_000_000)
    statuses = {}
    for alt_no, alt in (mappings.get('alternatives') or {}).items():
        if not alt.get('verified') or not official_evidence(alt.get('evidence_url')):
            statuses[alt_no] = '미검증'
            continue
        try:
            fetched = parse_official_alternative_page(fetch(official_alternative_url(alt_no)), alt_no)
            if fetched.get('promulgation_date') and fetched.get('law_number'):
                # API 지연 등으로 과거 공포기록을 되돌릴 수는 없음. 불일치 시 기존 검증값과 병행 점검.
                if (alt.get('promulgation_date') and alt['promulgation_date'] != fetched['promulgation_date']) or (alt.get('law_number') and str(alt['law_number']) != fetched['law_number']):
                    statuses[alt_no] = '공식자료 불일치(확인 필요)'
                    continue
                alt.update(fetched)
                statuses[alt_no] = '공식 페이지 재확인'
            else:
                statuses[alt_no] = '공포항목 미검출(기존 검증기록 유지)'
        except Exception as exc:
            statuses[alt_no] = '재조회 오류(기존 검증기록 유지): ' + type(exc).__name__
    return statuses


def append_verified_alternative_bills(bills, mappings):
    """의원발의 목록에 없는 위원회 대안을 별도 완료 의안으로 추가."""
    by_no = {str(b.get('number')): b for b in bills}
    for no, alt in (mappings.get('alternatives') or {}).items():
        if not (alt.get('verified') and re_date(str(alt.get('promulgation_date') or ''))
                and str(alt.get('law_number') or '').isdigit()
                and official_evidence(alt.get('evidence_url'))):
            continue
        row = by_no.get(no)
        if row is None:
            row = {'number': no, 'bill_id':'', 'title': alt.get('title') or TITLE + ' 일부개정법률안(대안)',
                   'date': alt.get('date') or '', 'proposer': alt.get('proposer') or '위원회 대안',
                   'committee': alt.get('committee') or '', 'status': alt.get('status') or '원안가결',
                   'url':alt['evidence_url'], 'official_alternative':True,
                   'details_ok':False, 'meetings_ok':False, 'meetings':[]}
            bills.append(row)
            by_no[no] = row
        row['official_alternative'] = True
        row['official_detail_url'] = alt['evidence_url']
        row['law_number'] = str(alt['law_number'])
        row['promulgation_source'] = alt['evidence_url']
        ds = dict(row.get('details') or {})
        ds.update({'PROMULGATION_DT': alt['promulgation_date']})
        if alt.get('plenary_date'):
            ds['PROC_DT'] = alt['plenary_date']
        if alt.get('plenary_result'):
            ds['PROC_RESULT_CD'] = alt['plenary_result']
        if alt.get('gov_transfer_date'):
            ds['GOV_SUBMIT_DT'] = alt['gov_transfer_date']
        row['details'] = ds
    return bills


def apply_verified_alternatives(bills, mappings):
    """확인된 원안→대안 연결을 공포 전부터 표시. 공포 여부는 별도로 확인."""
    count = 0
    links = mappings.get('links') or {}
    for bill in bills:
        bill.pop('related_alternative', None)
        no = str(bill.get('number') or '')
        entry = links.get(no) or {}
        if not isinstance(entry, dict) or entry.get('verified') is not True:
            continue
        if not any(mark.replace(' ', '') in str(bill.get('status') or '').replace(' ', '') for mark in ALT_MARKERS):
            continue
        alt_no = str(entry.get('alternative_bill_no') or '').strip()
        target = (mappings.get('alternatives') or {}).get(alt_no) or {}
        evidence = str(target.get('evidence_url') or entry.get('evidence_url') or '').strip()
        if not (re.fullmatch(r'22\d{5}', alt_no) and target.get('verified') and official_evidence(evidence)):
            continue
        published = str(target.get('promulgation_date') or '').strip()
        law_no = str(target.get('law_number') or '') if re_date(published) else ''
        bill['related_alternative'] = {
            'number': alt_no,
            'promulgation_date': published if re_date(published) and law_no.isdigit() else '',
            'law_number': law_no if re_date(published) and law_no.isdigit() else '',
            'evidence_url': evidence,
            'relationship_evidence_url': str(entry.get('relationship_evidence_url') or ''),
            'relationship_method': str(entry.get('relationship_method') or 'verified_source'),
            'plenary_date': str(target.get('plenary_date') or ''),
            'gov_transfer_date': str(target.get('gov_transfer_date') or ''),
            'note': str(entry.get('note') or '')[:250],
        }
        count += 1
    return count


def re_date(val):
    import re
    return bool(re.fullmatch(r'(?:19|20)\d{2}-?(?:0[1-9]|1[0-2])-?(?:0[1-9]|[12]\d|3[01])', val or ''))


def classify_bill(bill):
    """최신 단계 및 최종 처리결과를 분리. 대안반영폐기는 공포와 동일시하지 않는다."""
    status = str(bill.get('status') or '').strip()
    clean = status.replace(' ', '')
    details = bill.get('details') or {}
    dates = bill.get('dates') or {}
    def dt(k): return date_value(details, k) or str(dates.get(k) or '')
    alt = any(x.replace(' ', '') in clean for x in ALT_MARKERS)
    confirmed_alt = bill.get('related_alternative') or {}
    if alt:
        if confirmed_alt.get('number') and confirmed_alt.get('promulgation_date') and official_evidence(confirmed_alt.get('evidence_url')):
            return {'group':'completed', 'completion_kind':'promulgated', 'stage':'관련 대안 공포 확인',
                    'rank': 200, 'promulgation_date': confirmed_alt['promulgation_date']}
        return {'group':'completed', 'completion_kind':'alternative_unverified',
                'stage':'대안 연결 확인·공포 미확인' if confirmed_alt.get('number') else '대안반영(관련 대안 확인 필요)',
                'rank': 100, 'promulgation_date':''}
    promulgation = dt('PROMULGATION_DT') or dt('PROMUL_DT') or dt('PROM_DT')
    if promulgation or ('공포' in clean and '공포전' not in clean and '공포전' not in status):
        return {'group':'completed', 'completion_kind':'promulgated', 'stage':'공포 확인',
                'rank':200, 'promulgation_date':promulgation}
    if '철회' in clean:
        return {'group':'completed','completion_kind':'withdrawn','stage':'철회','rank':120,'promulgation_date':''}
    if '부결' in clean:
        return {'group':'completed','completion_kind':'rejected','stage':'부결','rank':130,'promulgation_date':''}
    if '폐기' in clean or '불부의' in clean:
        return {'group':'completed','completion_kind':'discarded','stage':'폐기','rank':140,'promulgation_date':''}
    if dt('GOV_SUBMIT_DT'):
        stage, rank = '정부 이송(공포 전)', 95
    elif dt('PROC_DT') or any(x in clean for x in ('가결', '의결')):
        # 원안가결·수정가결이 공포되었다고 추론하지 않는다.
        stage, rank = '본회의 의결(공포 미확인)', 90
    elif dt('LAW_PROC_DT'):
        stage, rank = '법사위 처리', 80
    elif dt('LAW_PRESENT_DT') and any(
            m.get('committee_type') == '법제사법위원회' and m.get('date')
            for m in bill.get('meetings', [])):
        stage, rank = '법사위 심사', 77
    elif dt('LAW_PRESENT_DT'):
        stage, rank = '법사위 상정', 75
    elif dt('LAW_SUBMIT_DT'):
        stage, rank = '법사위 접수', 70
    elif dt('CMT_PROC_DT'):
        # 심사결과가 대안반영·폐기일 수도 있어 '의결' 대신 공식 자료의 '처리' 사용.
        stage, rank = '소관위 처리', 65
    elif any(m.get('date') and (m.get('committee_type') == '법안심사소위원회' or
             (m.get('committee_type') == '소관위원회' and
              re.search(r'소위회의|소위원회|법안소위|법안심사소위', str(m.get('name') or ''))))
             for m in bill.get('meetings', [])):
        # 국회 공식 회의명 '제4차 소위회의'도 법안소위 기록으로 분류.
        # 기존 회의 식별자는 유지하여 과거 변경이력과의 연결을 보존한다.
        stage, rank = '소관위 심사(법안소위)', 58
    elif dt('CMT_PRESENT_DT') and any(
            m.get('committee_type') == '소관위원회' and m.get('date')
            for m in bill.get('meetings', [])):
        stage, rank = '소관위 심사', 57
    elif dt('CMT_PRESENT_DT'):
        stage, rank = '소관위 상정', 55
    elif dt('COMMITTEE_DT'):
        stage, rank = '소관위 접수', 45
    elif bill.get('date'):
        stage, rank = '접수(이후 단계 확인 필요)', 30
    else:
        stage, rank = '세부 심사단계 미확인', 999
    return {'group':'ongoing','completion_kind':'','stage':stage,'rank':rank,'promulgation_date':''}


def enrich_bills(key, bills, old_bills):
    previous = {b['number']: b for b in old_bills}
    responses = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        for response in pool.map(lambda b: get_details(key, b), bills):
            responses[response['number']] = response
    details_count = meetings_count = 0
    for bill in bills:
        r = responses.get(bill['number']) or {}
        old = previous.get(bill['number']) or {}
        if not bill.get('url'):
            bill['url'] = detail_link(bill.get('bill_id') or old.get('bill_id'), old.get('url'))
        if r.get('details_ok'):
            bill['details'] = {**(old.get('details') or {}), **(bill.get('details') or {}),
                               **{k:v for k,v in r['details'].items() if v}}
            bill['details_ok'] = True
            details_count += 1
        else:
            bill['details'] = bill.get('details') or old.get('details') or {}
            bill['details_ok'] = bool(bill.get('details'))
        if r.get('meetings_ok'):
            bill['meetings'] = r.get('meetings') or []
            bill['meetings_ok'] = True
            meetings_count += 1
        else:
            bill['meetings'] = old.get('meetings') or []
            bill['meetings_ok'] = False
        bill.update(classify_bill(bill))
    return {'details': details_count, 'meetings': meetings_count, 'total': len(bills)}


def normalize_date(value):
    """국회 회의일자 문자열을 YYYY-MM-DD로 정규화."""
    raw = str(value or '').strip()
    matched = re.search(r'((?:19|20)\d{2})[.\-/ ]?(0[1-9]|1[0-2])[.\-/ ]?([0-2]\d|3[01])', raw)
    if not matched:
        return ''
    output = '-'.join(matched.groups())
    try:
        datetime.strptime(output, '%Y-%m-%d')
    except ValueError:
        return ''
    return output


def normalized_committee(name):
    """위원회명에 붙은 공백·대괄호 등을 정규화. 부분 일치 여부는 별도 판정."""
    return re.sub(r'[^가-힣A-Za-z0-9]', '', str(name or ''))


def related_committees(bills):
    # 법제사법위원회는 모든 의안이 체계·자구 심사를 거칠 수 있어 포함.
    labels = {'행정안전위원회', '법제사법위원회'}
    for b in bills:
        if classify_bill(b)['group'] != 'ongoing':
            continue
        label = str(b.get('committee') or '').strip()
        if label and '위원회' in label and len(label) <= 40:
            labels.add(label)
    return sorted(labels)


def schedule_match_committee(text, committee):
    a, b = normalized_committee(text), normalized_committee(committee)
    # 예: '행정안전위원회' ↔ '행정안전위원회 법안심사제1소위원회'
    return bool(a and b and (a in b or b in a) and len(min((a,b),key=len)) >= 5)


def schedule_detail_url(value):
    """국회 위원회 공식 상세 일정 주소만 허용."""
    try:
        u = urlparse(str(value or '').strip())
        if (u.scheme == 'https' and u.hostname and u.hostname.endswith('.na.go.kr')
                and u.username is None and u.password is None
                and u.path == '/cmmit/schl/cmitSchl/view.do'
                and len(parse_qs(u.query).get('cmtSchSn', [])) == 1
                and parse_qs(u.query)['cmtSchSn'][0].isdigit()):
            return u.geturl()
    except ValueError:
        pass
    return SCHEDULE_URL


class _AgendaText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'):
            self.hidden += 1
        elif tag in ('br', 'p', 'div', 'li', 'tr') and not self.hidden:
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag in ('script', 'style') and self.hidden:
            self.hidden -= 1
        elif tag in ('p', 'div', 'li', 'tr') and not self.hidden:
            self.parts.append('\n')

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def agenda_entries(raw, bills):
    """ANGUN 안건 목록에서 제주특별법 의안번호 또는 정식 법률명만 매칭.

    번호 없는 위원장 대안도 별도 안건으로 보존. 제목이 같다는 이유로 기존 번호를 추정하지 않음.
    목록이 비어 있거나 구조가 확인되지 않으면 '없음'으로 판정하지 않음.
    """
    if not isinstance(raw, str) or not raw.strip():
        return '안건 미공개 또는 미제공', []
    parser = _AgendaText()
    parser.feed(unescape(raw))
    parser.close()
    lines = [' '.join(x.split()) for x in ''.join(parser.parts).splitlines() if x.strip()]
    known = {str(b.get('number') or ''): b for b in bills if b.get('number')}
    target = re.sub(r'\s+', '', TITLE)
    result = []
    seen = set()
    has_numbered = False
    for line in lines:
        prefix = re.match(r'^(\d+)\s*[.)]\s*', line)
        if prefix:
            has_numbered = True
        body = line[prefix.end():] if prefix else line
        body = re.sub(r'^[가-힣]\.\s*', '', body)
        no_match = re.match(r'^\[\s*(22\d{5})\s*\]\s*', body)
        no = no_match.group(1) if no_match else ''
        name = body[no_match.end():] if no_match else body
        compact = re.sub(r'\s+', '', name)
        # 의안 번호 일치 또는 법률명으로 시작하는 명시적 안건만 수집.
        if no not in known and not (compact.startswith(target) or compact.startswith('제주특별법')):
            continue
        # 공백이나 단순 언급만으로 매칭하지 않음.
        if no not in known and '법률안' not in compact:
            continue
        bill = known.get(no, {})
        proposer_match = re.search(r'\(([^()]*)\)\s*$', name)
        proposer = (proposer_match.group(1) if proposer_match else '')
        ident = 'bill:' + no if no else 'name:' + re.sub(r'\s+', '', name)
        if ident in seen:
            continue
        seen.add(ident)
        result.append({'id': ident, 'number': no,
                       'order': prefix.group(1) if prefix else '', 'title': name,
                       'proposer': proposer or bill.get('proposer', ''),
                       'url': bill.get('url', '') if no else ''})
    if result:
        return '제주특별법 안건 확인', result
    if has_numbered:
        return '공개 안건 중 제주특별법 없음', []
    return '안건 형식 미확인', []


def meeting_not_past(item, ts):
    """시각이 지난 회의를 상정 예정으로 오표시하지 않음. 시각 미확인 당일은 별도 판단."""
    day = str(item.get('date') or '')
    if day != ts[:10]:
        return day > ts[:10]
    match = re.fullmatch(r'(\d{1,2}):(\d{2})(?::\d{2})?', str(item.get('time') or '').strip())
    if not match:
        return False
    h, m = map(int, match.groups())
    return h < 24 and m < 60 and f'{h:02d}:{m:02d}' > ts[11:16]


def agenda_verified(item):
    return item.get('agenda_status') in ('제주특별법 안건 확인', '공개 안건 중 제주특별법 없음')


def normalize_schedule(row, kind):
    committee = date_value(row, 'COMMITTEE_NAME', 'COMM_NAME', 'CMT_NM')
    raw_date = date_value(row, 'MEETING_DATE', 'MEETTING_DATE', 'CONF_DATE', 'CONF_DT')
    meeting_date = normalize_date(raw_date)
    if not committee or not meeting_date:
        return None
    title = date_value(row, 'TITLE', 'MEETING_NAME', 'MEETING_TITLE', 'SUB_NAME') or kind
    clock = date_value(row, 'MEETING_TIME', 'MEETTING_TIME', 'CONF_TIME')
    session = date_value(row, 'SESS', 'SESSION', 'SESS_NO')
    degree = date_value(row, 'DEGREE', 'MEETING_COUNT')
    # 시간 변경은 동일 일정의 수정으로 감지해야 하므로 시간은 ID에 넣지 않음.
    base = '|'.join([kind, normalized_committee(committee), meeting_date, session, degree, title])
    identity = hashlib.sha256(base.encode('utf-8')).hexdigest()[:24]
    return {'id': identity, 'kind': kind, 'committee': committee,
            'date': meeting_date, 'time': clock, 'title': title,
            'session': session, 'degree': degree,
            'url': schedule_detail_url(row.get('LINK_URL2'))}


def get_committee_schedules(key, bills, at=None):
    """공식 위원회 전체회의·소위원회 일정 API 수집.

    각 위원회명으로 서버단 검색을 요청한다. API 지원 여부/결과는 실키 검증 필요.
    일부 API가 오류면 전체 성공으로 표시하지 않고 기존 자료를 유지한다.
    """
    clock = at or datetime.now(KST)
    if clock.tzinfo is None:
        clock = clock.replace(tzinfo=KST)
    first = (clock - timedelta(days=7)).date()
    last = (clock + timedelta(days=35)).date()
    committees = related_committees(bills)
    records = {}
    errors = []
    queries = 0
    for committee in committees:
        for code, kind in SCHEDULE_CODES:
            queries += 1
            try:
                rows = assembly_query(key, code, {'UNIT_CD': ASSEMBLY_UNIT_CD, 'COMMITTEE_NAME': committee}, max_results=1800)
            except (OSError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
                errors.append(code + ':' + committee + ':' + type(exc).__name__ + ':' + re.sub(r'[\r\n]+', ' ', str(exc))[:120])
                continue
            for row in rows:
                normalized = normalize_schedule(row, kind)
                if not normalized:
                    continue
                if not schedule_match_committee(normalized['committee'], committee):
                    continue
                date = datetime.strptime(normalized['date'], '%Y-%m-%d').date()
                if not first <= date <= last:
                    continue
                matched_bills = [b for b in bills if
                                 classify_bill(b)['group'] == 'ongoing' and
                                 (schedule_match_committee(normalized['committee'], b.get('committee', '')) or
                                  (normalized_committee(normalized['committee']) == normalized_committee('법제사법위원회')
                                   and classify_bill(b)['rank'] >= 70))]
                normalized['related_bill_numbers'] = sorted(set(str(b['number']) for b in matched_bills))
                status, entries = agenda_entries(row.get('ANGUN'), bills)
                normalized['agenda_status'] = status
                normalized['agenda_items'] = entries
                normalized['confirmed_bill_numbers'] = sorted({x['number'] for x in entries if x['number']})
                records[normalized['id']] = normalized
    return sorted(records.values(), key=lambda x: (x['date'], x['time'], x['committee'], x['kind'])), errors, queries


def detect_schedule_events(old, schedules, ts, source_ok):
    """기존 일정 변경 감지 유지. 안건 변화는 별도로 감지하고 조회 실패는 삭제로 해석하지 않음."""
    if not source_ok:
        return []
    previous = {item['id']: item for item in old.get('committee_schedules', [])}
    previous_ok = old.get('sources', {}).get('schedule', {}).get('status') == '정상'
    changes = []
    for item in schedules:
        before = previous.get(item['id']) or {}
        prefix = f"{item['committee']} · {item['title']} · {item['date']} {item['time']}"
        common = {'number': '', 'schedule_id': item['id'],
                  'title': f"{item['committee']} {item['kind']} 일정",
                  'related_bill_numbers': item['related_bill_numbers'],
                  'confirmed_bill_numbers': item['confirmed_bill_numbers'],
                  'detected': ts, 'url': item['url']}
        if previous_ok and (not before or before.get('time') != item.get('time')):
            action = '위원회 일정 신규' if not before else '위원회 일정 변경'
            message = prefix if not before else f"{prefix} · 회의시간 {before.get('time') or '미확인'} → {item.get('time') or '미확인'}"
            changes.append({**common, 'kind': action, 'related_bill_numbers': [], 'confirmed_bill_numbers': [],
                            'message': message + ' · ' + item['agenda_status']})

        # 미제공/오류가 있더라도 마지막 정상 안건 목록을 비교 기준으로 유지.
        prior = before.get('agenda_baseline')
        if prior is None and agenda_verified(before):
            prior = before.get('agenda_items', [])
        if not agenda_verified(item):
            if prior is not None:
                item['agenda_baseline'] = prior
            continue
        current = item['agenda_items']
        item['agenda_baseline'] = current
        # 이미 예정시간이 지난 회의는 과거 기준자료로 편입만 함.
        if not meeting_not_past(item, ts):
            continue
        old_map = {a['id']: a for a in (prior or [])}
        new_map = {a['id']: a for a in current}
        for aid, entry in new_map.items():
            if aid not in old_map:
                kind = '제주특별법 심사 예정 안건 신규 확인' if prior is None else '제주특별법 심사 예정 안건 추가'
            elif old_map[aid]['title'] != entry['title']:
                kind = '제주특별법 심사 예정 안건 변경'
            else:
                continue
            changes.append({**common, 'kind': kind, 'number': entry['number'],
                            'related_bill_numbers': [entry['number']] if entry['number'] else [],
                            'confirmed_bill_numbers': [entry['number']] if entry['number'] else [],
                            'title': entry['title'], 'message': prefix + ' · ' + entry['title']})
        if prior is not None:
            for aid, entry in old_map.items():
                if aid not in new_map:
                    changes.append({**common, 'kind': '제주특별법 예정 안건 목록 변경',
                                    'number': entry['number'], 'title': entry['title'],
                                    'related_bill_numbers': [entry['number']] if entry['number'] else [],
                                    'confirmed_bill_numbers': [],
                                    'message': prefix + ' · 최신 공개 목록에서 미검출(취소 여부 미확인): ' + entry['title']})
    return changes

def detect_events(old, bills, assembly_ok, ts):
    changes = []
    if assembly_ok and old.get('sources', {}).get('assembly', {}).get('status') in ('정상', '일부 확인'):
        prev = {b['number']: b for b in old.get('bills', [])}
        for bill in bills:
            before = prev.get(bill['number'])
            if before is None:
                try:
                    proposed = datetime.strptime(normalize_date(str(bill.get('date') or '')), '%Y-%m-%d').replace(tzinfo=KST)
                    checked = datetime.strptime(ts[:16], '%Y-%m-%d %H:%M').replace(tzinfo=KST)
                    historical = (checked-proposed).days > 7
                except ValueError:
                    historical = False
                changes.append({'kind': '기존 의안 편입' if historical else '신규 의안', 'number': bill['number'], 'title': bill['title'],
                    'message': f"의안번호 {bill['number']} · {bill['proposer']} · {bill['date']} {'과거 제출 의안 수집범위 확대' if historical else '신규 접수 확인'}",
                    'detected': ts, 'url': bill['url']})
            elif before.get('status') != bill.get('status'):
                changes.append({'kind': '처리결과 변경', 'number': bill['number'], 'title': bill['title'],
                    'message': f"의안번호 {bill['number']} · {before.get('status', '미확인')} → {bill.get('status', '미확인')}",
                    'detected': ts, 'url': bill['url']})
            elif before.get('details_ok') and bill.get('details_ok') and (classify_bill(before)['stage'] != bill.get('stage')):
                changes.append({'kind': '심사단계 변경', 'number': bill['number'], 'title': bill['title'],
                    'message': f"의안번호 {bill['number']} · {classify_bill(before)['stage']} → {bill.get('stage')}",
                    'detected': ts, 'url': bill['url']})
            if (before and bill.get('related_alternative') and
                tuple((before.get('related_alternative') or {}).get(k) for k in ('number','promulgation_date','law_number')) !=
                tuple(bill['related_alternative'].get(k) for k in ('number','promulgation_date','law_number'))):
                linked = bill['related_alternative']
                is_published = bool(linked.get('promulgation_date') and linked.get('law_number'))
                kind = '관련 대안 공포 확인' if is_published else '관련 대안 자동 연결'
                msg = (f"원안 {bill['number']} → 대안 {linked['number']} · 법률 제{linked['law_number']}호 · {linked['promulgation_date']} 공포 확인"
                       if is_published else f"원안 {bill['number']} → 대안 {linked['number']} 식별자 연결 확인 · 공포 여부 추가 확인 중")
                changes.append({'kind': kind, 'number': bill['number'], 'title': bill['title'],
                    'message': msg, 'detected': ts, 'url': linked['evidence_url'],
                    'related_bill_numbers': [bill['number'], linked['number']]})
            if before:
                changes.extend(meeting_changes(before, bill, bill, ts))
    return changes


def enrich_reference_ids(key, bills, old_bills, ts, max_queries=8):
    """상세 API에서 직접 참조식별자를 보완. 실패 시 과거 참조 보존.

    이미 참조를 받은 의안은 반복조회하지 않는다. 미발견 의안은 24시간마다 재시도.
    """
    prev = {str(b.get('number')): b for b in old_bills}
    pending = []
    def should_retry(checked):
        if not checked:
            return True
        try:
            moment = datetime.strptime(str(checked)[:16], '%Y-%m-%d %H:%M')
            return (datetime.now(KST).replace(tzinfo=None) - moment).total_seconds() >= 86400
        except ValueError:
            return True

    for b in bills:
        before = prev.get(str(b.get('number'))) or {}
        b['ref_ids'] = sorted(set((b.get('ref_ids') or []) + (before.get('ref_ids') or [])))
        b['reference_checked_at'] = before.get('reference_checked_at') or ''
        if not (absorbed(b) or is_alternative(b)) or b['ref_ids']:
            continue
        if not valid_bill_id(b.get('bill_id')) or not should_retry(b.get('reference_checked_at')):
            continue
        pending.append(b)
    stats = {'candidates':len(pending), 'queried':0, 'references_found':0, 'errors':0,
             'query_cap':max_queries}
    if not pending:
        return stats

    def inspect(b):
        try:
            rows = assembly_query(key, 'BILLINFODETAIL', {'BILL_ID': b['bill_id']}, 100)
            matching = [r for r in rows if str(r.get('BILL_ID') or '') == str(b['bill_id'])]
            refs = sorted(set(x for row in matching for col in REFERENCE_KEYS
                              for x in as_references(row.get(col))))
            return (b['number'], refs, '')
        except Exception as exc:
            return (b['number'], [], type(exc).__name__)

    selected = pending[:max_queries]
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        reports = list(pool.map(inspect, selected))
    got = {number:(refs,error) for number,refs,error in reports}
    for b in selected:
        refs,error=got[b['number']]
        stats['queried'] += 1
        b['reference_checked_at'] = ts
        if error:
            stats['errors'] += 1
        elif refs:
            b['ref_ids'] = sorted(set(b.get('ref_ids',[]) + refs))
            stats['references_found'] += len(refs)
    return stats


def combine_alternatives(bills, seed, old, discovery_complete=False):
    """공식 API 참조식별자를 우선, 기존 공식확인 기록은 항상 보존한다."""
    mappings = {'description': '국회 공식 직접 참조 + 기존 검증 사례',
                'links': dict(seed.get('links') or {}),
                'alternatives': dict(seed.get('alternatives') or {})}
    archived = old.get('automatic_alternative_links') or {}
    fresh, ambiguous = link_by_explicit_reference(bills) if discovery_complete else ({}, [])
    auto_links = dict(archived)
    auto_links.update(fresh)
    for original_no, link in auto_links.items():
        # 기존의 공식 확인 수기 기록이 우선. 중복 등록 방지.
        if original_no not in mappings['links']:
            mappings['links'][original_no] = dict(link)
    for bill in bills:
        if not is_alternative(bill):
            continue
        no = str(bill['number'])
        if no not in mappings['alternatives']:
            mappings['alternatives'][no] = {
                'title': bill['title'], 'date': bill.get('date') or '',
                'proposer': bill.get('proposer') or '위원장',
                'committee': bill.get('committee') or '',
                'status': bill.get('status') or '미처리',
                'plenary_date': (bill.get('details') or {}).get('PROC_DT') or '',
                'promulgation_date': '', 'law_number': '', 'verified': True,
                'evidence_url': official_alternative_url(no),
                'source': 'official_assembly_integrated_api',
            }
    unresolved = [str(b['number']) for b in bills if
                  any(mark.replace(' ', '') in str(b.get('status') or '').replace(' ', '') for mark in ALT_MARKERS)
                  and str(b['number']) not in mappings['links']]
    return mappings, auto_links, {'discovered_direct_links':len(fresh),
                                 'persisted_auto_links':len(auto_links),
                                 'ambiguous_originals':ambiguous,
                                 'unresolved_originals':unresolved,
                                 'tracked_alternatives':len(mappings['alternatives'])}



# proposal-summary-v1: 국회 제안이유 원문 수집 및 원문 기반 문장 발췌.
SUMMARY_CODE = 'BPMBILLSUMMARY'
SUMMARY_FIELDS = ('BILL_SUMMARY','SUMMARY','SUMMARY_CN','BILL_SUMMARY_CN','BILL_SUMMARY_CONT',
                  'SUMMARY_CONTENT','PROPOSE_REASON','PROPOSAL_REASON','BILL_REASON','BILL_SUMRY',
                  'BILL_SUMMARY_TEXT','BILL_SUMMARY_CONTENT','BILL_SUMMRY','BILL_CONT','BILL_CONTENT',
                  'BILL_CN','BILL_SUMMARY_HTML','BILL_SUMMARY_NM','SUMMRY','SUMMARY_TEXT',
                  'PROPOSE_REASON_CN','PROPOSAL_REASON_CN','BILL_SMMRY','SMMRY','제안이유 및 주요내용')
SUMMARY_KEYS = ('proposal_text','proposal_summary','proposal_summary_source','proposal_summary_checked_at',
                'proposal_summary_status','proposal_summary_attempted_at','proposal_summary_field')

def plain_proposal(value):
    text = unescape(str(value or '')).replace('\r\n','\n').replace('\r','\n')
    text = re.sub(r'(?is)<(?:script|style)\b[^>]*>.*?</(?:script|style)>','',text)
    text = re.sub(r'(?i)</?(?:br|p|div|li|tr|ul|ol)\b[^>]*>', '\n', text)
    text = re.sub(r'</?[A-Za-z][^>]*>', '', text)
    return '\n'.join(re.sub(r'[^\S\n]+',' ',line).strip() for line in text.splitlines()).strip()

def proposal_from_rows(rows, bill):
    number, bid = str(bill.get('number') or ''), str(bill.get('bill_id') or '')
    candidates = []
    for row in rows:
        if not isinstance(row, dict): continue
        row_no = str(row.get('BILL_NO') or '').strip()
        row_id = str(row.get('BILL_ID') or '').strip()
        if row_no and row_no != number: continue
        if row_id and bid and row_id != bid: continue
        # 다른 재의요구 기록을 원안에 붙이지 않음. 식별자 없는 응답은 단건, 번호 일치만 허용.
        if not (bid and row_id == bid) and not (len(rows)==1 and row_no==number and not row_id): continue
        fields = [(k, plain_proposal(row.get(k))) for k in SUMMARY_FIELDS if isinstance(row.get(k),str)]
        fields = [(k,t) for k,t in fields if len(t)>=20 and re.search(r'[가-힣]{3,}',t) and not t.startswith(('http://','https://'))]
        # 명세 변경 시 제목이 포함된 명백한 본문 필드만 안전하게 인식.
        if not fields:
            fields = [(str(k),plain_proposal(v)) for k,v in row.items() if isinstance(v,str) and len(v)>35 and re.search(r'제안\s*이유|주요\s*내용',v)]
        if fields:
            candidates.append(max(fields,key=lambda x:len(x[1])))
    if not candidates: return '', ''
    field, text = max(candidates,key=lambda x:len(x[1]))
    return text, field

def extract_proposal_summary(text):
    # 원문 문장을 재작성하지 않으며 조문·수치·권한주체를 임의로 바꾸지 않는다.
    text = plain_proposal(text)
    combined = re.search(r'제안\s*이유\s*(?:및|와|과)\s*주요\s*내용',text)
    if combined: text = text[combined.end():].strip()
    standalone = re.search(r'(?:^|\n)\s*주요\s*내용\s*[:：]?\s*(?:\n|$)',text)
    body = text[standalone.end():].strip() if standalone else re.sub(r'^\s*제안\s*이유\s*[:：]?\s*','',text).strip()
    body = re.sub(r'\n{2,}', '\n',body)
    chunks = re.split(r'(?<=[.!?])\s+(?=[가-힣A-Za-z「“(])|\n(?=\s*(?:[가-하][.]\s|[0-9]+[.]\s|[ㅇ○●]))',body)
    chunks = [re.sub(r'\s+',' ',x).strip() for x in chunks if len(x.strip())>=15]
    if not chunks: return re.sub(r'\s+',' ',body).strip()
    if standalone:
        chosen=chunks[:2]
    else:
        preferred=[x for x in chunks if re.search(r'^(이에|따라서|그러므로|이를 위해|이러한|이에 따라)|하고자 함|하려는 것임|하려는 것임\.|정하도록 함|신설함|개정하고자',x)]
        chosen=(preferred[-2:] if preferred else chunks[-1:])
    return '\n'.join(chosen)

def enrich_proposal_summaries(key, bills, old_bills, ts):
    prev={str(b.get('number')):b for b in old_bills}
    tasks=[]
    checked=datetime.strptime(ts[:16],'%Y-%m-%d %H:%M').replace(tzinfo=KST)
    for b in bills:
        old=prev.get(str(b.get('number')), {})
        if old and str(old.get('bill_id') or '')==str(b.get('bill_id') or ''):
            for k in SUMMARY_KEYS:
                if k in old: b[k]=old[k]
        if b.get('proposal_text') and b.get('proposal_summary_source')==SUMMARY_CODE:
            continue
        if not key: continue
        if not re.fullmatch(r'22\d{5}',str(b.get('number') or '')): continue
        try:
            last=datetime.strptime(str(b.get('proposal_summary_attempted_at') or '')[:16],'%Y-%m-%d %H:%M').replace(tzinfo=KST)
            if checked-last < timedelta(hours=6): continue
        except ValueError: pass
        tasks.append(b)
    def fetch_summary(b):
        try:
            rows=assembly_query(key,SUMMARY_CODE,{'BILL_NO':str(b['number'])},100)
            text,field=proposal_from_rows(rows,b)
            if not text:
                return {'proposal_summary_status':'원문 미확인','proposal_summary_attempted_at':ts}
            summary=extract_proposal_summary(text)
            if not summary: return {'proposal_summary_status':'원문 미확인','proposal_summary_attempted_at':ts}
            return {'proposal_text':text,'proposal_summary':summary,'proposal_summary_source':SUMMARY_CODE,
                    'proposal_summary_field':field,'proposal_summary_checked_at':ts,
                    'proposal_summary_attempted_at':ts,'proposal_summary_status':'정상'}
        except Exception as exc:
            # 인증키나 응답 본문은 로그에 출력하지 않음.
            print('PROPOSAL SUMMARY ERROR', b.get('number'), type(exc).__name__, file=sys.stderr)
            return {'proposal_summary_status':'조회 오류','proposal_summary_attempted_at':ts}
    batch=tasks[:30]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        for b,result in zip(batch,pool.map(fetch_summary,batch)): b.update(result)
    confirmed=sum(bool(b.get('proposal_text') and b.get('proposal_summary_source')==SUMMARY_CODE) for b in bills)
    errors=sum(b.get('proposal_summary_status')=='조회 오류' for b in bills)
    return {'status':'정상' if bills and confirmed==len(bills) else '일부 확인' if confirmed else '미확인',
            'checked_at':ts,'confirmed':confirmed,'total':len(bills),'queries':len(batch),'errors':errors}


def main():
    old = json.loads(PATH.read_text(encoding='utf-8')) if PATH.exists() else {}
    ts = now()
    bills = old.get('bills', [])
    sources = dict(old.get('sources', {}))
    assembly_ok = schedule_ok = False
    schedules = old.get('committee_schedules', [])
    ak = os.getenv('ASSEMBLY_API_KEY', '').strip()
    sources.pop('law', None)
    coverage = {'details': 0, 'meetings': 0, 'total': len(bills)}
    integrated_ok = False
    reference_stats = {}
    discovery_message = '인증키 미설정'
    if not ak:
        sources['assembly'] = {'status': '인증키 미설정', 'checked_at': ts}
    else:
        members, integrated = None, None
        try:
            members = get_assembly(ak)
        except Exception as exc:
            print('MEMBER BILL API ERROR', type(exc).__name__, str(exc), file=sys.stderr)
        try:
            integrated = get_integrated_assembly(ak)
            integrated_ok = bool(integrated)
            discovery_message = '정상' if integrated_ok else '검색결과 없음'
        except Exception as exc:
            discovery_message = '조회 오류: ' + type(exc).__name__
            print('INTEGRATED BILL API ERROR', type(exc).__name__, str(exc), file=sys.stderr)
        if members is not None or integrated_ok:
            new_bills, additions = merge_integrated_bills(members or [], integrated or [])
            if new_bills:
                coverage = enrich_bills(ak, new_bills, bills)
                reference_stats = enrich_reference_ids(ak, new_bills, bills, ts)
                bills = new_bills
                assembly_ok = True
                sources['assembly'] = {'status': '정상' if members is not None and integrated_ok else '일부 확인',
                                       'checked_at': ts, 'integrated_additions': additions}
            else:
                sources['assembly'] = {'status': '조회 오류', 'checked_at': ts}
        else:
            sources['assembly'] = {'status': '조회 오류', 'checked_at': ts}
    sources['integrated_bills'] = {'status': discovery_message, 'checked_at': ts}
    if assembly_ok:
        try:
            new_schedules, schedule_errors, schedule_queries = get_committee_schedules(ak, bills)
            if schedule_errors:
                sources['schedule'] = {'status': '일부 확인', 'checked_at': ts,
                                       'queries': schedule_queries, 'errors': len(schedule_errors)}
                print('SCHEDULE ERROR', '; '.join(schedule_errors), file=sys.stderr)
                # 부분 조회는 신규로 단정하지 않는다. 지난 자료를 그대로 유지한다.
            else:
                schedules = new_schedules
                for item in schedules:
                    item['agenda_checked_at'] = ts
                schedule_ok = True
                sources['schedule'] = {'status': '정상', 'checked_at': ts,
                                       'queries': schedule_queries, 'count': len(schedules)}
        except Exception as exc:
            sources['schedule'] = {'status': '조회 오류', 'checked_at': ts}
            print('SCHEDULE ERROR', type(exc).__name__, str(exc), file=sys.stderr)
    else:
        sources['schedule'] = {'status': '국회 API 미확인', 'checked_at': ts}
    if not assembly_ok:
        for b in bills:
            b['url'] = detail_link(b.get('bill_id'), b.get('url'))
            b.update(classify_bill(b))
    # 국회 통합 의안검색에서 위원장안도 자동 발견.
    # 원안-대안 관계는 해당 API의 직접 참조 식별자가 실제 양쪽 의안에 매칭될 때에만 확정.
    try:
        manual_links = json.loads(LINK_PATH.read_text(encoding='utf-8')) if LINK_PATH.exists() else {'links': {}, 'alternatives': {}}
    except (ValueError, OSError) as exc:
        print('ALTERNATIVE LINK FILE ERROR', type(exc).__name__, str(exc), file=sys.stderr)
        manual_links = {'links': {}, 'alternatives': {}}
    mappings, auto_links, auto_stats = combine_alternatives(bills, manual_links, old, discovery_complete=integrated_ok)
    alternative_status = refresh_verified_alternatives(mappings)
    bills = append_verified_alternative_bills(bills, mappings)
    confirmed_links = apply_verified_alternatives(bills, mappings)
    sources['alternatives'] = {'status': '공식 API 자동 탐색' if integrated_ok else '기존 검증 기록 유지(통합 API 미확인)',
                               'checked_at': ts, 'details': alternative_status,
                               'linked': confirmed_links, 'detail_reference_scan':reference_stats, **auto_stats,
                               'note':'의원안·정부안·위원회 대안 자동 탐색. 원안-대안은 공식 직접 참조식별자가 있는 경우만 연결. 미확인 관계는 임의 추정하지 않음.'}
    for b in bills:
        b.update(classify_bill(b))
    sources['proposal_summary'] = enrich_proposal_summaries(ak if assembly_ok else '', bills, old.get('bills', []), ts)
    events = detect_events(old, bills, assembly_ok, ts)
    events.extend(detect_schedule_events(old, schedules, ts, schedule_ok))
    for item in schedules:
        item['agenda_upcoming'] = bool(schedule_ok and meeting_not_past(item, ts) and item.get('agenda_items'))
        item['agenda_fresh'] = schedule_ok
    repaired_history, invalid_events = repair_event_history(old.get('events', []), bills, old.get('bills', []))
    repaired_new, invalid_new = repair_event_history(events, bills, old.get('bills', []))
    def event_identity(ev):
        return (ev.get('kind'), ev.get('number'), ev.get('message'), ev.get('schedule_id') or '')
    cutoff = datetime.now(KST) - timedelta(days=730)
    def retained(event):
        try: return datetime.strptime(str(event.get('detected') or '')[:16], '%Y-%m-%d %H:%M').replace(tzinfo=KST) >= cutoff
        except ValueError: return True
    old_events = [ev for ev in repaired_history if retained(ev)]
    # 동일한 회의 이벤트의 재수집으로 최초 감지시각이 갱신되지 않도록 함.
    prior_meeting_keys = {event_identity(ev) for ev in old_events if ev.get('meeting_key')}
    events = [ev for ev in repaired_new if not ev.get('meeting_key') or event_identity(ev) not in prior_meeting_keys]
    seen = {event_identity(ev) for ev in events}
    history = (events + [ev for ev in old_events if event_identity(ev) not in seen])[:1000]
    archived = {event_identity(ev): ev for ev in old.get('invalidated_events', []) if retained(ev)}
    for ev in invalid_events + invalid_new:
        archived.setdefault(event_identity(ev), ev)
    invalidated_events = list(archived.values())[:1000]
    source_detail = {'status': '정상' if coverage['details'] == coverage['total'] and coverage['total'] else '일부 확인' if coverage['details'] else '미확인',
                     'checked_at': ts, **coverage}
    sources['detail'] = source_detail
    new = {'checked_at': ts, 'bills': bills, 'events': history, 'sources': sources,
           'committee_schedules': schedules,
           'invalidated_events': invalidated_events,
           'scope': '22대 의원발의법률안 + 국회 통합 의안검색에서 확인된 정부안·위원장 대안. 원안-대안 관계는 공식 API 참조식별자 직접일치 및 기등록 검증 사례만 사용. 관계 미확인 원안은 별도 관리. 공포는 법제처 공식 의안 상세에서 날짜/법률번호 확인 시에만 표시.',
           'automatic_alternative_links': auto_links,
           'recent_days': 7}
    PATH.parent.mkdir(parents=True, exist_ok=True)
    PATH.write_text(json.dumps(new, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(f"오감지 변경이력 제외 {len(invalid_events) + len(invalid_new)}건")
    print(f"검증된 원안-대안 공포 연결 {confirmed_links}건")
    print(f"의안 {len(bills)}건 · 새 변경 {len(events)}건 · 위원회 일정 {len(schedules)}건 · 일정조회 {sources['schedule']['status']} · 국회 {sources['assembly']['status']} · 제안이유 {sources['proposal_summary']['confirmed']}/{len(bills)}건")


if __name__ == '__main__':
    main()