import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from app.access import Actor
from app.domain.contracts import POLICY
from app.domain.cohorts import partition
from app.errors import Conflict
from tests.support import CatalogCase, PUBLISHER, VIEWER

TRIP = {
    "command": "verify_window",
    "payload": {"guard_version": 1, "docket": "week-13", "start": 0, "end": 10080,
                "control_exposed": 100, "control_complaints": 1,
                "guided_exposed": 100, "guided_complaints": 12,
                "edition": 1, "reviewer": "desk-7",
                "verification": "deduplicated-households"},
}


def build_representatives():
    representatives, index = {}, 0
    while len(representatives) < 10000:
        household = f"counter-rep-{index}"
        representatives.setdefault(partition(household, POLICY)[0], household)
        index += 1
    return representatives


class ProbeServiceTests(CatalogCase):
    def setUp(self):
        super().setUp()
        self.representatives = build_representatives()

    def trip_then_probe(self, width=4, key="probe-open"):
        generation = self.seed()
        self.operate(TRIP, "trip", generation)
        generation += 1
        probe = {
            "command": "start_probe",
            "payload": {"guard_version": 2, "bucket_count": width, "ticket": "fix-17"},
        }
        opened = self.operate(probe, key, generation)
        return generation + 1, opened

    def operate(self, command, key, generation):
        body = {"command": command["command"], "expected_generation": generation,
                "payload": command["payload"]}
        return self.edit("operate", body, key, PUBLISHER)

    def search(self, bucket):
        return self.catalog.search(VIEWER, {"household": self.representatives[bucket],
                                            "topic": "membership"})

    def guided_buckets(self):
        return {bucket for bucket in range(10000)
                if self.search(bucket)["served_arm"] == "guided"}

    def test_idempotent_retry_does_not_add_slots_and_roster_is_fixed(self):
        generation, opened = self.trip_then_probe()
        # 主管凭原单重试：相同幂等键读回同一结果，不产生新发布、不新增名额。
        retry_body = {"command": "start_probe", "expected_generation": generation - 1,
                      "payload": {"guard_version": 2, "bucket_count": 4, "ticket": "fix-17"}}
        retry = self.edit("operate", retry_body, "probe-open", PUBLISHER)
        self.assertEqual(retry, opened)
        self.assertEqual(self.catalog.status()["generation"], generation)
        # 已生效的当班名单照旧：披露两次收窄后仍是开单时冻结的四个桶。
        self.assertEqual(self.guided_buckets(), {2000, 2001, 2002, 2003})

    def test_replay_with_different_content_under_same_key_is_rejected(self):
        generation, _ = self.trip_then_probe()
        conflicting = {"command": "start_probe", "expected_generation": generation - 1,
                       "payload": {"guard_version": 2, "bucket_count": 8, "ticket": "fix-17"}}
        with self.assertRaises(Conflict):
            self.edit("operate", conflicting, "probe-open", PUBLISHER)
        self.assertEqual(self.guided_buckets(), {2000, 2001, 2002, 2003})

    def test_four_counters_serve_all_households_within_p95_latency_budget(self):
        self.trip_then_probe()
        # 预热连接与快照，避免把首调用的建连成本计入当班等待。
        self.search(0)
        workers = 4
        barrier = Barrier(workers)
        buckets = list(range(10000))

        def serve(index):
            barrier.wait(timeout=10)
            local = []
            for bucket in buckets[index::workers]:
                start = time.perf_counter()
                result = self.search(bucket)
                local.append((time.perf_counter() - start, result["served_arm"],
                              result["experiment"], result["edition"]))
            return local

        with ThreadPoolExecutor(max_workers=workers) as pool:
            batches = list(pool.map(serve, range(workers)))
        timings, arms, experiments, editions = [], [], [], []
        for batch in batches:
            for elapsed, arm, experiment, edition in batch:
                timings.append(elapsed)
                arms.append(arm)
                experiments.append(experiment)
                editions.append(edition)
        self.assertEqual(len(timings), 10000)
        timings.sort()
        p95_ms = timings[int(0.95 * len(timings)) - 1] * 1000
        self.assertLessEqual(p95_ms, 15.0, f"p95={p95_ms:.3f}ms 超过 15ms")
        # 四台柜机合起来，分步材料仍只发给冻结名单里的四个桶，各桶一户。
        guided = sum(1 for arm in arms if arm == "guided")
        guided_buckets = {bucket for bucket in range(10000)
                          if self.search(bucket)["served_arm"] == "guided"}
        self.assertEqual(guided, 4)
        self.assertEqual(guided_buckets, {2000, 2001, 2002, 2003})
        # 同一次问答里的实验归属与材料对应同一班（同一发布 edition）。
        self.assertEqual(set(editions), {POLICY["edition"]})
        self.assertTrue(all(experiment in {"disclosure", "navigation"} for experiment in experiments))
