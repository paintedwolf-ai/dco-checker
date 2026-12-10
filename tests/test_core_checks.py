import copy
import unittest
from dco_checker import Obsolete, Refused
from dco_checker.checks import Audit
from dco_checker.engine import Config, make_evidence
from dco_checker.transport import APIError


class API:
    repository = "org/repo"
    def __init__(self):
        self.checks, self.posts = [], 0
        self.post_error, self.patch_error = False, False
        self.unlisted = set()
    def api(self, path, payload=None, method=None):
        if method == "POST":
            self.posts += 1
            check = {"id": len(self.checks) + 1, "app": {"id": 15368}, **copy.deepcopy(payload)}
            self.checks.append(check)
            if self.post_error:
                self.post_error = False
                raise APIError("lost response", ambiguous=True)
            return check
        if method == "PATCH":
            check = self.checks[int(path.split('/')[-1]) - 1]
            check.update(copy.deepcopy(payload))
            if self.patch_error:
                self.patch_error = False
                raise APIError("lost response", ambiguous=True)
            return check
        if "check-runs?" in path:
            checks = [check for check in self.checks if check["id"] not in self.unlisted]
            return {"total_count": len(checks), "check_runs": copy.deepcopy(checks)}
        return copy.deepcopy(self.checks[int(path.split('/')[-1]) - 1])


def publisher(api, run_id=10, attempt=1):
    evidence = make_evidence("org/repo", "a" * 40, [], None, "b" * 40, "c" * 40)
    return Audit(api, "a" * 40, evidence, Config("b" * 40, run_id, attempt, "https://github.com/org/repo/actions/runs/10", "c" * 40))


class ChecksTests(unittest.TestCase):
    def hidden_check(self, unavailable):
        api = API()
        check = publisher(api)
        check.start()
        api.unlisted.add(1)
        original = api.api
        def read(path, payload=None, method=None):
            if path.endswith("/check-runs/1") and method is None:
                failure = unavailable()
                if failure:
                    raise failure
            return original(path, payload, method)
        api.api = read
        sleeps = []
        check.sleep = sleeps.append
        return api, check, sleeps

    def test_new_check_404_converges_without_replaying_creation(self):
        missing = [APIError("unavailable", status=404), None]
        api, check, sleeps = self.hidden_check(lambda: missing.pop(0))
        self.assertEqual(check.authority()["id"], 1)
        self.assertEqual(sleeps, [1])
        self.assertEqual(api.posts, 1)
        # Once observed, disappearance of that check fails immediately.
        missing.append(APIError("gone", status=404))
        with self.assertRaisesRegex(APIError, "gone"):
            check.authority()
        self.assertEqual(sleeps, [1])

    def test_unresolved_404_expired_creation_and_permission_denial_refuse(self):
        for code, expired, expected in [(404, False, [1, 2, 4, 8]), (404, True, []), (403, False, [])]:
            with self.subTest(code=code, expired=expired):
                api, check, sleeps = self.hidden_check(lambda: APIError("denied", status=code))
                if expired:
                    check.clock = lambda: check.visibility_until + 1
                with self.assertRaisesRegex(APIError, "denied"):
                    check.authority()
                self.assertEqual(sleeps, expected)
                self.assertEqual(api.posts, 1)

    def test_late_newer_publisher_or_different_direct_id_refuses(self):
        api, check, _ = self.hidden_check(lambda: APIError("unavailable", status=404))
        check.sleep = lambda delay: publisher(api, run_id=11).start()
        with self.assertRaises(Obsolete):
            check.authority()
        api, check, _ = self.hidden_check(lambda: None)
        api.unlisted.add(9)
        api.checks[0] = {**api.checks[0], "id": 9}
        with self.assertRaisesRegex(Refused, "identity was lost"):
            check.authority()

    def test_lost_post_response_reconciles_without_second_post(self):
        api = API()
        api.post_error = True
        check = publisher(api)
        check.start()
        check.finish("success", "certified")
        self.assertEqual(api.posts, 1)
        self.assertEqual(api.checks[0]["conclusion"], "success")

    def test_lost_patch_response_reconciles_applied_result(self):
        api = API()
        check = publisher(api)
        check.start()
        api.patch_error = True
        check.finish("failure", "missing sign-off")
        self.assertTrue(api.checks[0]["output"]["summary"].endswith("missing sign-off"))

    def test_newer_execution_blocks_obsolete_publication(self):
        api = API()
        old, new = publisher(api, 10), publisher(api, 11)
        old.start()
        new.start()
        new.finish("failure", "current evidence rejected")
        with self.assertRaises(Obsolete):
            old.finish("success", "obsolete result")
        self.assertEqual(api.checks[0]["status"], "in_progress")
        self.assertEqual(api.checks[1]["conclusion"], "failure")

    def test_unlisted_own_check_finishes_through_its_identity(self):
        api = API(); check = publisher(api); check.start()
        api.unlisted.add(1)
        check.finish("success", "certified")
        self.assertEqual(api.checks[0]["conclusion"], "success")

    def test_unlisted_own_check_recovers_an_ambiguous_completion(self):
        api = API(); check = publisher(api); check.start()
        api.unlisted.add(1)
        api.patch_error = True
        check.finish("failure", "missing sign-off")
        self.assertEqual(api.checks[0]["conclusion"], "failure")

    def test_unlisted_own_check_still_yields_to_a_newer_execution(self):
        api = API()
        old, new = publisher(api, 10), publisher(api, 11)
        old.start(); new.start()
        api.unlisted.add(1)
        with self.assertRaises(Obsolete):
            old.finish("success", "obsolete result")
        self.assertEqual(api.checks[0]["status"], "in_progress")

    def test_unlisted_own_check_with_foreign_identity_is_refused(self):
        for field, value in [("app", {"id": 1}), ("head_sha", "c" * 40), ("external_id", "dco:v2:10:1:" + "e" * 64)]:
            api = API(); check = publisher(api); check.start()
            api.unlisted.add(1)
            api.checks[0][field] = value
            with self.assertRaises(Refused):
                check.finish("success", "bad publisher")
            self.assertEqual(api.checks[0]["status"], "in_progress")

    def test_duplicate_execution_identity_is_refused(self):
        api = API()
        check = publisher(api)
        check.start()
        api.checks.append({**api.checks[0], "id": 2})
        with self.assertRaisesRegex(Refused, "Duplicate"):
            check.finish("success", "ambiguous")

    def test_same_evidence_retry_recovers_its_identified_check(self):
        api = API()
        publisher(api).start()
        retry = publisher(api)
        retry.start()
        retry.finish("success", "recovered")
        self.assertEqual(api.posts, 1)

    def test_unexpected_app_and_target_are_refused(self):
        for field, value in [("app", {"id": 1}), ("head_sha", "c" * 40), ("name", "other")]:
            api = API()
            check = publisher(api)
            check.start()
            api.checks[0][field] = value
            with self.assertRaises(Refused):
                check.finish("success", "bad publisher")

    def test_completed_duplicate_reuses_same_immutable_check(self):
        api = API()
        first = publisher(api)
        first.start()
        first.finish("success", "certified")
        duplicate = publisher(api)
        duplicate.start()
        self.assertEqual(duplicate.check["status"], "completed")
        self.assertEqual(api.posts, 1)

    def test_pending_and_terminal_output_identify_actual_execution(self):
        import json
        api = API()
        check = publisher(api)
        check.start()
        pending = api.checks[0]["output"]
        self.assertIn("[Certification run](https://github.com/org/repo/actions/runs/10)", pending["summary"])
        record = json.loads(pending["text"].removeprefix("```json\n").removesuffix("\n```"))
        self.assertEqual(record["external_id"], check.external_id)
        self.assertEqual(record["run_id"], 10)
        self.assertEqual(record["checker_revision"], "b" * 40)
        self.assertEqual(record["caller_revision"], "c" * 40)
        # Mimic GitHub's suite/details URL rewriting; explicit provenance survives.
        api.checks[0]["details_url"] = "https://github.com/org/repo/runs/123"
        check.finish("success", "certified")
        self.assertEqual(api.checks[0]["output"]["text"], pending["text"])
        self.assertIn("actions/runs/10", api.checks[0]["output"]["summary"])

    def test_malformed_success_response_recovers_confirmed_get(self):
        api = API(); check = publisher(api); check.start()
        original_api = api.api
        def malformed(path, payload=None, method=None):
            response = original_api(path, payload, method)
            return {"unexpected": "body"} if method == "PATCH" else response
        api.api = malformed
        check.finish("success", "certified")
        self.assertEqual(check.check["status"], "completed")
        self.assertEqual(check.check["conclusion"], "success")

    def test_unconfirmed_normal_patch_responses_never_claim_completion(self):
        api = API(); check = publisher(api); check.start()
        original_api = api.api
        patches = []
        def ignored(path, payload=None, method=None):
            if method == "PATCH":
                patches.append(payload)
                return {"unexpected": "body"}
            return original_api(path, payload, method)
        api.api = ignored
        with self.assertRaisesRegex(Refused, "could not be confirmed"):
            check.finish("success", "certified")
        self.assertEqual(len(patches), 2)
        self.assertEqual(api.checks[0]["status"], "in_progress")

    def test_contradictory_completion_get_refuses_before_retry(self):
        api = API(); check = publisher(api); check.start()
        original_api = api.api
        patches = []
        def contradictory(path, payload=None, method=None):
            if method == "PATCH":
                patches.append(payload)
                return {}
            response = original_api(path, payload, method)
            if payload is None and "check-runs?" not in path:
                response["head_sha"] = "d" * 40
            return response
        api.api = contradictory
        with self.assertRaises(Refused):
            check.finish("success", "certified")
        self.assertEqual(len(patches), 1)
