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
    if not oc:
        sources['law'] = {'status': '인증키 미설정', 'checked_at': ts}
    else:
        try:
            law = get_law(oc)
            law_ok = True
            sources['law'] = {'status': '정상', 'checked_at': ts}
        except Exception as exc:
            sources['law'] = {'status': '조회 오류', 'checked_at': ts}
            print('LAW ERROR', type(exc).__name__, str(exc), file=sys.stderr)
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
    events = detect_events(old, bills, law, assembly_ok, law_ok, ts)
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
    new = {'checked_at': ts, 'bills': bills, 'law': law, 'events': history, 'sources': sources,
           'committee_schedules': schedules,
           'invalidated_events': invalidated_events,
           'scope': '22대 의원발의법률안 + 국회 통합 의안검색에서 확인된 정부안·위원장 대안. 원안-대안 관계는 공식 API 참조식별자 직접일치 및 기등록 검증 사례만 사용. 관계 미확인 원안은 별도 관리. 공포는 법제처 공식 의안 상세에서 날짜/법률번호 확인 시에만 표시.',
           'automatic_alternative_links': auto_links,
           'recent_days': 30}
    PATH.parent.mkdir(parents=True, exist_ok=True)
    PATH.write_text(json.dumps(new, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(f"오감지 변경이력 제외 {len(invalid_events) + len(invalid_new)}건")
    print(f"검증된 원안-대안 공포 연결 {confirmed_links}건")
    print(f"의안 {len(bills)}건 · 새 변경 {len(events)}건 · 위원회 일정 {len(schedules)}건 · 일정조회 {sources['schedule']['status']} · 국회 {sources['assembly']['status']} · 법제처 {sources['law']['status']}")


if __name__ == '__main__':
    main()
