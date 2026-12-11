from unittest import TestCase
from app.domain.contracts import RECORDS, POLICY
from app.domain.cohorts import in_probe_roster, partition
from app.domain.engine import evaluate
from app.domain.workflow import apply

CTX = {'actor':'demo-viewer','role':'viewer','generation':1,'revision':1}
QUERY = {'household':'household-1','topic':'membership'}
WINDOW = {'guard_version':1,'docket':'week-13','start':0,'end':10080,'control_exposed':100,'control_complaints':1,'guided_exposed':100,'guided_complaints':12,'edition':1,'reviewer':'desk-7','verification':'deduplicated-households'}


def trip_guard():
    return apply('verify_window', WINDOW, RECORDS, POLICY, CTX)['changes'][0]


def open_probe(width=4, ticket='fix-17', guard=None):
    guard = guard or trip_guard()
    payload = {'guard_version': guard['version'], 'bucket_count': width, 'ticket': ticket}
    return apply('start_probe', payload, [guard], POLICY, CTX)['changes'][0]


# 每个桶选一个稳定代表户（与披露边界无关，只依赖 salt 的稳定哈希）。
_BUCKET_REP = {}


def representative(bucket):
    if not _BUCKET_REP:
        index = 0
        while len(_BUCKET_REP) < 10000:
            household = f'probe-rep-{index}'
            _BUCKET_REP.setdefault(partition(household, POLICY)[0], household)
            index += 1
    return _BUCKET_REP[bucket]


def evaluate_bucket(bucket, guard, policy):
    return evaluate({'household': representative(bucket), 'topic': 'membership'},
                    [*RECORDS[:2], guard], policy, CTX)


class GuardTests(TestCase):
    def result(self, query=QUERY, rows=RECORDS):
        return evaluate(query, rows, POLICY, CTX)

    def test_live_change_recomputes_result(self):
        change = apply('verify_window', WINDOW, RECORDS, POLICY, CTX)
        self.assertEqual(self.result()['items'][0]['id'], 'FAQ-B')
        self.assertEqual(self.result(rows=[*RECORDS[:2], *change['changes']])['items'][0]['id'], 'FAQ-A')
        self.assertEqual(change['response']['statistics']['lift_bps'], 1100)

    def test_stable_household_assignment(self):
        self.assertEqual(partition('household-1', POLICY), partition('household-1', dict(POLICY)))
        self.assertEqual(self.result()['assigned_arm'], 'guided')

    def test_disclosure_excludes_navigation(self):
        key = next(f'disclosure-{i}' for i in range(100) if partition(f'disclosure-{i}', POLICY)[1]=='disclosure')
        result = self.result(dict(QUERY, household=key))
        self.assertEqual(result['served_arm'], 'control')
        self.assertEqual(result['reason'], 'disclosure-exclusive')

    def test_low_sample_does_not_trip(self):
        result = apply('verify_window', dict(WINDOW,guided_exposed=12), RECORDS, POLICY, CTX)
        self.assertEqual(result['response']['decision'], 'insufficient')
        self.assertFalse(result['response']['paused'])

    def test_reject_complaints_above_denominator(self):
        with self.assertRaises(ValueError):
            apply('verify_window', dict(WINDOW, guided_complaints=101), RECORDS, POLICY, CTX)

    def test_no_overlap_or_replay(self):
        guard = apply('verify_window', WINDOW, RECORDS, POLICY, CTX)['changes'][0]
        for docket in ('week-13','next'):
            with self.assertRaises(ValueError):
                apply('verify_window', dict(WINDOW, guard_version=2, docket=docket), [guard], POLICY, CTX)

    def test_resume_requires_clean_window(self):
        guard = apply('verify_window', WINDOW, RECORDS, POLICY, CTX)['changes'][0]
        with self.assertRaises(ValueError):
            apply('resume_guidance', {'guard_version':2,'ticket':'ok','window':'week-13'}, [guard], POLICY, CTX)
        probe = apply('start_probe', {'guard_version':2,'bucket_count':500,'ticket':'fix-17'}, [guard], POLICY, CTX)['changes'][0]
        probe_household = next(f'sample-{i}' for i in range(400) if 2000<=partition(f'sample-{i}',POLICY)[0]<2500)
        query = dict(QUERY,household=probe_household)
        self.assertEqual(self.result(query,[*RECORDS[:2],probe])['reason'],'half-open-probe')
        self.assertEqual(self.result(rows=[*RECORDS[:2],probe])['served_arm'],'control')
        with self.assertRaises(ValueError):
            apply('verify_window',dict(WINDOW,guard_version=3,docket='next',start=10080,end=20160,guided_complaints=1), [probe], POLICY, CTX)
        clean = apply('verify_window', dict(WINDOW,guard_version=3,docket='next',start=10080,end=20160,guided_complaints=1,probe_ticket='fix-17'), [probe], POLICY, CTX)['changes'][0]
        resumed = apply('resume_guidance', {'guard_version':4,'ticket':'ok','window':'next'}, [clean], POLICY, CTX)
        self.assertFalse(resumed['response']['paused'])

    def test_missing_guard_defaults_to_control(self):
        self.assertEqual(self.result(rows=RECORDS[:2])['items'][0]['id'], 'FAQ-A')

    def test_scope_and_dirty_identifier(self):
        self.assertEqual(self.result(dict(QUERY,topic='loan-price'))['items'], [])
        with self.assertRaises(ValueError):
            self.result(dict(QUERY,household=True))


class ProbeRosterTests(TestCase):
    """试开名单在开立时冻结，换班（披露边界调整）不得增删名额。"""

    def guided_buckets(self, guard, policy):
        return {bucket for bucket in range(10000)
                if evaluate_bucket(bucket, guard, policy)['served_arm'] == 'guided'}

    def test_probe_freezes_exact_roster_and_ignores_disclosure_shrink(self):
        probe = open_probe(width=4)
        self.assertEqual((probe['probe_start'], probe['probe_end']), (2000, 2004))
        # 披露实验先减到前 1998 桶，再减到前 1996 桶，两次都不增批名额。
        for disclosure_end in (2000, 1998, 1996):
            policy = dict(POLICY, disclosure_end=disclosure_end)
            self.assertEqual(self.guided_buckets(probe, policy), {2000, 2001, 2002, 2003})

    def test_buckets_leaving_disclosure_do_not_steal_probe_slots(self):
        probe = open_probe(width=4)
        policy = dict(POLICY, disclosure_end=1996)
        # 刚退出披露实验的四桶（1996-1999）首次来咨询，不进试开名单，领标准材料。
        for bucket in range(1996, 2000):
            result = evaluate_bucket(bucket, probe, policy)
            self.assertEqual(result['experiment'], 'navigation')
            self.assertEqual(result['served_arm'], 'control')
            self.assertNotEqual(result['reason'], 'half-open-probe')

    def test_returning_probe_households_keep_guided_materials_after_shift(self):
        probe = open_probe(width=4)
        policy = dict(POLICY, disclosure_end=1996)
        # 原先拿到分步材料的四桶里回来的家庭，沿用同一份分步材料。
        for bucket in range(2000, 2004):
            result = evaluate_bucket(bucket, probe, policy)
            self.assertEqual((result['experiment'], result['served_arm'], result['reason']),
                             ('navigation', 'guided', 'half-open-probe'))
            self.assertEqual(result['items'][0]['id'], 'FAQ-B')

    def test_disclosure_households_keep_attribution_and_standard_materials(self):
        probe = open_probe(width=4)
        policy = dict(POLICY, disclosure_end=1996)
        disclosure_bucket = next(bucket for bucket in range(1996)
                                 if evaluate_bucket(bucket, probe, policy)['experiment'] == 'disclosure')
        result = evaluate_bucket(disclosure_bucket, probe, policy)
        self.assertEqual((result['experiment'], result['served_arm'], result['reason']),
                         ('disclosure', 'control', 'disclosure-exclusive'))
        self.assertEqual(result['items'][0]['id'], 'FAQ-A')

    def test_disclosure_expansion_yields_to_mutual_exclusion_without_growing_roster(self):
        # 披露实验反向扩边时，与披露范围重叠的名单桶让位于披露互斥，名额仍不膨胀。
        probe = open_probe(width=4)
        policy = dict(POLICY, disclosure_end=2002)
        self.assertEqual(self.guided_buckets(probe, policy), {2002, 2003})
        for bucket in (2000, 2001):
            result = evaluate_bucket(bucket, probe, policy)
            self.assertEqual((result['experiment'], result['served_arm'], result['reason']),
                             ('disclosure', 'control', 'disclosure-exclusive'))

    def test_probe_roster_membership_helper(self):
        probe = open_probe(width=4)
        for bucket in range(10000):
            self.assertEqual(in_probe_roster(bucket, probe), 2000 <= bucket < 2004)
        self.assertFalse(in_probe_roster(2001, trip_guard()))  # 无试开凭证时无名单

    def test_cannot_open_a_second_probe_while_one_is_active(self):
        probe = open_probe(width=4)
        # 试开仍在生效时，任何新的 start_probe（即便是新凭证）都被拒绝，名额不增加。
        with self.assertRaises(ValueError):
            apply('start_probe', {'guard_version': probe['version'], 'bucket_count': 4, 'ticket': 'fix-18'},
                  [probe], POLICY, CTX)
        with self.assertRaises(ValueError):
            apply('start_probe', {'guard_version': probe['version'], 'bucket_count': 4, 'ticket': 'fix-17'},
                  [probe], POLICY, CTX)

    def test_resume_clears_probe_and_a_later_trip_can_reopen(self):
        probe = open_probe(width=4)
        clean = apply('verify_window',
                      dict(WINDOW, guard_version=probe['version'], docket='next',
                           start=10080, end=20160, guided_complaints=1, probe_ticket='fix-17'),
                      [probe], POLICY, CTX)['changes'][0]
        resumed = apply('resume_guidance',
                        {'guard_version': clean['version'], 'ticket': 'ok', 'window': 'next'},
                        [clean], POLICY, CTX)['changes'][0]
        self.assertFalse(resumed['paused'])
        self.assertEqual((resumed['probe_start'], resumed['probe_end'], resumed['probe_ticket']),
                         (0, 0, None))
        # 再次熔断后可以凭新凭证重开试开，名单按当时披露边界重新冻结。
        retripped = apply('verify_window',
                          dict(WINDOW, guard_version=resumed['version'], docket='later',
                               start=20160, end=30240),
                          [resumed], POLICY, CTX)['changes'][0]
        self.assertTrue(retripped['paused'])
        reopened = apply('start_probe',
                         {'guard_version': retripped['version'], 'bucket_count': 4, 'ticket': 'fix-19'},
                         [retripped], POLICY, CTX)['changes'][0]
        self.assertEqual((reopened['probe_start'], reopened['probe_end']), (2000, 2004))
