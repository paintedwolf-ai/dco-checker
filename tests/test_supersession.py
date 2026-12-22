"""Competing publishers share a gate but own distinct evidence checks."""
import copy
import io
import unittest
from contextlib import redirect_stdout

from dco_checker.engine import Config, make_evidence, run
from dco_checker.publication import Publication
from dco_checker.transport import APIError
from test_dco_check import Consumer, pull, sha


def config(number, attempt, caller):
    return Config(sha(900), number, attempt, f"https://github.com/org/repo/actions/runs/{number}", sha(caller))


class Race(Consumer):
    def __init__(self, event="merge_group"):
        super().__init__()
        self.event = event
        self.target = sha(2001) if event == "merge_group" else sha(1)
        self.entries = [dict(id="one", baseCommit={"oid": sha(1000)},
                             headCommit={"oid": self.target}, pullRequest=pull())]
        self.payload = {"merge_group": {"base_ref": "refs/heads/main", "base_sha": sha(1000),
                                         "head_sha": self.target}, "inputs": {"pull_request": "1"}}
        self.ci = dict(id=10, run_attempt=1, repository={"full_name": self.repository},
                       event=event, head_sha=self.target)
        self.newer = config(11, 1, 902)
        self.interleave = True
        self.mutate = lambda: None
        self.outcome = None

    def publish(self):
        self.interleave = False
        evidence = make_evidence(self.repository, self.target, self.members, self.payload.get("merge_group"),
                                 self.newer.revision, self.newer.caller_revision)
        winner = Publication(self, self.target, evidence, self.newer)
        winner.start()
        if self.outcome:
            winner.finish(self.outcome, "current evidence", "current policy")
        self.mutate()
        self.shared = copy.deepcopy(self.statuses)
        self.current = copy.deepcopy(self.checks[-1])
        self.writes.clear()

    def api(self, path, payload=None, method=None):
        # Race the final audit ownership read, after membership was revalidated.
        if self.interleave and self.checks and "/check-runs?" in path:
            self.publish()
        return super().api(path, payload, method)

    def execute(self):
        with redirect_stdout(io.StringIO()):
            return run(self, self.event, self.payload, config(10, 1, 901))


class SupersessionTests(unittest.TestCase):
    def test_newer_gate_and_audit_with_different_evidence_retire_only_own_pending_check(self):
        for outcome in (None, "success", "failure"):
            for newer in (config(11, 1, 902), config(10, 2, 902)):
                with self.subTest(outcome=outcome, newer=newer):
                    race = Race()
                    race.newer, race.outcome = newer, outcome
                    self.assertEqual(race.execute(), 0)
                    old, winner = race.checks
                    self.assertNotEqual(old["external_id"].split(":")[-1], winner["external_id"].split(":")[-1])
                    self.assertEqual(winner, race.current)
                    self.assertEqual(race.statuses, race.shared)
                    self.assertEqual([method for method, _ in race.writes], ["PATCH"])
                    self.assertEqual((old["status"], old["conclusion"]), ("completed", "neutral"))
                    self.assertIn(old["external_id"], old["output"]["text"])

    def test_newer_owner_before_start_leaves_every_record_unchanged(self):
        race = Race()
        race.publish()
        self.assertEqual(race.execute(), 0)
        self.assertEqual(race.writes, [])

    def test_manual_dispatch_including_queue_recovery_does_not_report_certification(self):
        for event in ("workflow_dispatch", "merge_group"):
            race = Race(event)
            race.ci["event"] = "workflow_dispatch"
            self.assertEqual(race.execute(), 1)
            self.assertEqual(race.statuses, race.shared)
            self.assertEqual(race.checks[0]["conclusion"], "neutral")

    def test_contradictions_and_incomplete_evidence_permit_no_writes(self):
        for mutate in (
            lambda r: r.members[0].update(isDraft=True),
            lambda r: r.entries.clear(),
            lambda r: r.ci.update(head_sha=sha(3000)),
            lambda r: r.ci.update(run_attempt=2),
            lambda r: r.statuses.pop(),
            lambda r: r.statuses[-1].update(creator={"id": 1}),
            lambda r: r.checks[-1].update(id=0),
            lambda r: r.checks[-1].update(app={"id": 1}),
            lambda r: r.checks[-1].update(head_sha=sha(3000)),
            lambda r: r.checks[-1].update(external_id="dco:v2:11:1:" + "a" * 64),
            lambda r: r.checks[-1].update(status="completed", conclusion="neutral"),
            lambda r: r.checks[-1].update(status="completed", conclusion="stale"),
            lambda r: r.checks[-1].update(status="unknown"),
            lambda r: r.checks.append(dict(r.checks[0], id=3)),
            lambda r: r.checks[0].update(id=3),
        ):
            with self.subTest(case=mutate.__code__.co_firstlineno):
                race = Race()
                race.mutate = lambda: mutate(race)
                self.assertEqual(race.execute(), 1)
                self.assertEqual(race.writes, [])

    def test_uncertain_neutral_patch_never_replayed(self):
        for applied in (True, False):
            race = Race()
            api = race.api
            attempts = []

            def lost(path, payload=None, method=None):
                if method == "PATCH":
                    attempts.append(path)
                    if applied:
                        api(path, payload, method)
                    raise APIError("response lost", ambiguous=True)
                return api(path, payload, method)

            race.api = lost
            self.assertEqual(race.execute(), 0 if applied else 1)
            self.assertEqual(attempts, ["repos/org/repo/check-runs/1"])
            self.assertEqual(race.statuses, race.shared)
