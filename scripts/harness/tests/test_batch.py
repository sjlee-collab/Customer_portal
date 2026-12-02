"""L1 배치 테스트 — EventBridge 배치 3종을 only_test 모드로 안전 검증.

실행: python scripts/harness/tests/test_batch.py
배경: overdue/license/contract 배치는 매일 새벽 전체 티켓·계약을 스캔한다. 예전엔
      테스트로 invoke하면 실 운영 데이터의 알림이 실 채널로 중복 발송되고, 계약 배치는
      운영 계약 상태를 실제로 UPDATE해서 검증 자체가 불가능했다(하네스 사각지대).
      api-layer 배치에 only_test 모드를 추가 — '[테스트]' 라벨 행만 스캔한다.

검증:
  - overdue_batch: 기한 지난 '[테스트]' 티켓만 지연 알림. 마감 당일/미래는 제외(날짜 판정).
    only_test 없이는 절대 호출하지 않는다(운영 스캔 방지).
  - license_expiry_notice: '[테스트]' 고객사의 targetDate 만료 라이선스만 알림.
  - expire_contracts: 종료일 지난 '[테스트]' 진행중 계약만 '만료'로 UPDATE.
    ⚠ 운영 계약 불변 — 라벨 없는 계약은 건드리지 않음을 대조 확인.

알림은 log_notification으로 판정(슬랙은 '[테스트]' 라벨 라우팅으로 테스트 채널행).
데이터는 전부 [테스트] 라벨 + finally 정리.
"""
import sys, os, datetime
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'lib'))
from itest import dget, dpost, dpatch, ddel, batch, wipe_ticket, notif_rows, wait_notif, tname, temail, Checker


def kst_today():
    return (datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(hours=9)).date()


def run():
    t = Checker('L1 배치(only_test)')
    created = {'companies': [], 'users': [], 'tickets': [], 'contracts': [], 'licenses': []}
    try:
        today = kst_today()
        yst = (today - datetime.timedelta(days=1)).isoformat()
        d7 = (today + datetime.timedelta(days=7)).isoformat()
        co_name = tname('배치 회사')
        co = dpost('companies', {'name': co_name, 'status': 'active'})['body']['id']
        u = dpost('users', {'email': temail('batchT'), 'name': tname('배치고객'), 'role': 'customer',
                            'company_id': co, 'is_active': True})['body']['id']
        created['companies'].append(co); created['users'].append(u)

        def mk_ticket(label, due, status='in_progress'):
            tid = dpost('tickets', {'title': tname(label), 'category': 'other', 'status': status,
                                    'created_by': u, 'company_id': co, 'company_name': tname('배치 회사'),
                                    'due_date': due}, role='admin')['body']['id']
            created['tickets'].append(tid); return tid

        # ── overdue_batch ── 기한 지난 티켓만 알림
        t_over = mk_ticket('지연 티켓', yst)              # 어제 마감 → 초과
        t_today = mk_ticket('당일 티켓', today.isoformat())  # 오늘 마감 → 초과 아님
        r = batch('overdue_batch', only_test=True)
        t.check('overdue_batch 200', r.get('status') == 200, 'status=%s body=%s' % (r.get('status'), r.get('body')))
        ov = wait_notif(t_over, 'slack', 1)
        t.check('지연 티켓 초과 알림', any(x.get('event_type') == 'overdue' for x in ov),
                '실제=%s' % [x.get('event_type') for x in ov])
        td = notif_rows(t_today, 'slack')
        t.check('당일 티켓 초과 알림 없음', len(td) == 0, '실제=%d건' % len(td))
        # processed 카운트에 테스트 티켓이 잡혔는지(운영 전체가 아니라)
        t.check('processed 최소 1(테스트 스코프)', (r.get('body') or {}).get('processed', 0) >= 1,
                'processed=%s' % (r.get('body') or {}).get('processed'))

        # ── expire_contracts ── 종료일 지난 '[테스트]' 진행중 계약만 만료
        c_exp = dpost('company_contracts', {'company_id': co, 'contract_name': tname('만료대상 계약'),
                                            'status': '진행중', 'end_date': yst}, role='admin')['body']['id']
        c_live = dpost('company_contracts', {'company_id': co, 'contract_name': tname('유효 계약'),
                                             'status': '진행중', 'end_date': d7}, role='admin')['body']['id']
        created['contracts'] += [c_exp, c_live]
        r = batch('expire_contracts', only_test=True)
        t.check('expire_contracts 200', r.get('status') == 200, 'status=%s' % r.get('status'))
        def cstatus(cid):
            rows = dget('company_contracts', {'select': 'status', 'id': 'eq.' + cid}, role='admin').get('body') or []
            return rows[0]['status'] if rows else None
        t.check('종료일 지난 계약 → 만료', cstatus(c_exp) == '만료', 'status=%s' % cstatus(c_exp))
        t.check('유효 계약은 진행중 유지', cstatus(c_live) == '진행중', 'status=%s' % cstatus(c_live))
        # 운영 계약 불변 검증 — 라벨 없는 진행중·기한지난 계약이 있어도 안 바뀌어야(only_test 스코프)
        # (운영 데이터를 만들지 않고, 반환 목록이 전부 [테스트] 라벨인지로 대신 확인)
        changed = (r.get('body') or {}).get('contracts') or []
        t.check('변경 대상이 전부 [테스트] 라벨', all(str(x).startswith('[테스트]') for x in changed),
                '변경=%s' % changed)

        # ── license_expiry_notice ── '[테스트]' 고객사의 targetDate 만료 라이선스만
        lic = dpost('company_licenses', {'company_id': co, 'contract_id': c_live,
                                         'product_info': tname('Tableau'), 'license_type': 'Creator',
                                         'quantity': 5, 'status': '활성', 'end_date': d7}, role='admin')['body']['id']
        created['licenses'].append(lic)
        t0 = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        r = batch('license_expiry_notice', only_test=True, date=d7)
        t.check('license_expiry_notice 200', r.get('status') == 200, 'status=%s body=%s' % (r.get('status'), r.get('body')))
        # 라이선스 알림은 ticket_id가 없어 알림행 판정 불가 — 대신 배치의 집계 응답으로 단언.
        # (예전엔 ok 기본값 True라 body에 키가 없어도 통과 — 배치가 깨져도 200이면 PASS였다. T2-2)
        body = r.get('body') or {}
        t.check('라이선스 배치: 테스트 라이선스 집계됨', body.get('expiring', 0) >= 1,
                'expiring=%s body=%s' % (body.get('expiring'), body))
        t.check('라이선스 배치: targetDate 반영', body.get('targetDate') == d7,
                'targetDate=%s 기대=%s' % (body.get('targetDate'), d7))
        # 채널 — 공통 + 영업 두 곳(2026-12-02). 예전엔 집계 건수만 봐서 채널이 빠져도 통과했다.
        # 라이선스 알림은 ticket_id가 없어 시각 하한 + 본문의 회사명으로 이 실행의 행만 고른다.
        # only_test라 두 통 모두 테스트 채널행(is_test)이어야 한다 — 실 채널로 새면 실패.
        logs = dget('log_notification', {'select': 'recipient,is_test,content',
                                         'event_type': 'eq.license_expiry', 'created_at': 'gte.' + t0,
                                         'limit': '200'}, role='admin').get('body') or []
        mine = [x for x in logs if co_name in (x.get('content') or '')]
        recips = sorted({x.get('recipient') for x in mine})
        t.check('라이선스 알림: 공통 채널 대상', '#고객지원포탈-공통' in recips, 'recipients=%s' % recips)
        t.check('라이선스 알림: 영업 채널 대상', '#영업-슬랙채널' in recips, 'recipients=%s' % recips)
        t.all_of('라이선스 알림: 전부 테스트 표시(실 채널 미발송)', mine, lambda x: x.get('is_test') is True, min_n=2)
    finally:
        for x in created['tickets']:
            if len(dget('tickets', {'select': 'id', 'id': 'eq.' + x}, role='admin').get('body') or []):
                wipe_ticket(x)
        for x in created['licenses']: ddel('company_licenses', x, role='admin')
        for x in created['contracts']: ddel('company_contracts', x, role='admin')
        for x in created['users']: ddel('users', x, role='admin')
        for x in created['companies']: ddel('companies', x, role='admin')
    return t.report()


if __name__ == '__main__':
    sys.exit(0 if run() else 1)
