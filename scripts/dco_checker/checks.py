"""A pending check identifies each execution; ambiguous writes are reconciled."""
import json
import time
from urllib.parse import urlencode
from . import AUDIT_NAME, POLICY_VERSION, Refused, SETTLE_DELAYS, Superseded
from .statuses import IDENTITY
from .transport import APIError


class Audit:
    def __init__(self, github, sha, evidence, config):
        self.github, self.sha, self.evidence, self.config = github, sha, evidence, config
        self.external_id = f"dco:v2:{config.run_id}:{config.attempt}:{evidence['digest']}"
        self.check = None
        transport = getattr(github, "transport", None)
        self.clock = getattr(transport, "clock", time.monotonic)
        self.sleep = getattr(transport, "sleep", time.sleep)
        self.visibility_until = 0
        self.visibility_delays = iter(SETTLE_DELAYS)

    def output(self, title, summary):
        # GitHub Actions may attach custom checks to an existing app suite and
        # rewrite details_url. Correlate execution using our explicit output,
        # never the suite workflow or GitHub-generated check details link.
        provenance = {"run_url": self.config.run_url, "run_id": self.config.run_id,
                      "attempt": self.config.attempt, "external_id": self.external_id,
                      "evidence_digest": self.evidence["digest"],
                      "checker_revision": self.config.revision, "caller_revision": self.config.caller_revision, "policy_version": POLICY_VERSION}
        return {"title": title,
                "summary": f"[Certification run]({self.config.run_url}) · attempt {self.config.attempt}\n\n" + summary,
                "text": "```json\n" + json.dumps(provenance, sort_keys=True) + "\n```"}

    def inventory(self):
        checks, page, total = [], 1, None
        while True:
            query = urlencode({"check_name": AUDIT_NAME, "filter": "all", "per_page": 100, "page": page})
            response = self.github.api(f"repos/{self.github.repository}/commits/{self.sha}/check-runs?{query}")
            if (not isinstance(response, dict) or type(response.get("total_count")) is not int or
                response["total_count"] < 0 or not isinstance(response.get("check_runs"), list)):
                raise Refused("Malformed check inventory")
            if total is not None and total != response["total_count"]:
                raise Refused("Check inventory changed during pagination")
            total = response["total_count"]
            nodes = response["check_runs"]
            if any(not isinstance(check, dict) or type(check.get("id")) is not int or check["id"] <= 0 for check in nodes):
                raise Refused("Invalid check inventory entry")
            checks += nodes
            if len({c["id"] for c in checks}) != len(checks) or len(checks) > total:
                raise Refused("Repeated check inventory")
            if len(checks) == total:
                return checks
            if len(nodes) != 100:
                raise Refused("Incomplete check inventory")
            page += 1

    def validate(self, check):
        if (not isinstance(check, dict) or type(check.get("id")) is not int or check["id"] <= 0 or
            check.get("name") != AUDIT_NAME or check.get("head_sha") != self.sha or
            not isinstance(check.get("app"), dict) or check["app"].get("id") != 15368 or
            check.get("external_id") != self.external_id):
            raise Refused("Check response does not match expected target, execution and GitHub Actions publisher")

    def identify(self, checks):
        for check in checks:
            if check.get("name") == AUDIT_NAME and (not isinstance(check.get("app"), dict) or check["app"].get("id") != 15368):
                raise Refused("DCO check was published by an unexpected app")
            if check.get("name") == AUDIT_NAME and check.get("head_sha") != self.sha:
                raise Refused("DCO audit belongs to another target")
        matching = [check for check in checks if check.get("external_id") == self.external_id]
        if len(matching) > 1:
            raise Refused("Duplicate checks for one execution; publication refused")
        if matching:
            self.validate(matching[0])
        return matching[0] if matching else None

    def reconcile(self):
        checks = self.inventory()
        identified = self.identify(checks)
        for check in checks:
            match = IDENTITY.fullmatch(check.get("external_id") or "")
            if check.get("name") == AUDIT_NAME and match:
                if (int(match[1]), int(match[2])) > (self.config.run_id, self.config.attempt):
                    raise Superseded("A newer DCO execution superseded this invocation")
        return identified

    def retire(self, successor):
        checks = self.inventory()
        own = self.identify(checks)
        (run, attempt, digest), state = successor
        expected = f"dco:v2:{run}:{attempt}:{digest}"
        newer = []
        for check in checks:
            match = IDENTITY.fullmatch(check.get("external_id") or "")
            if check.get("name") == AUDIT_NAME and match and (int(match[1]), int(match[2])) >= (run, attempt):
                newer.append(check)
        if len(newer) != 1 or newer[0]["external_id"] != expected:
            raise Refused("Newer DCO gate and audit do not agree")
        winner = newer[0]
        # The audit can complete just before its terminal status is posted.
        pending = winner.get("status") == "in_progress" and winner.get("conclusion") is None
        concluded = winner.get("status") == "completed" and winner.get("conclusion") in ("success", "failure")
        if not ((state == "pending" and (pending or concluded)) or
                (concluded and (state == "success") == (winner["conclusion"] == "success"))):
            raise Refused("Newer DCO audit does not support its gate state")
        if self.check is None and own is None:
            return
        if own is None or self.check is None or own["id"] != self.check["id"]:
            raise Refused("Superseded audit identity was lost")
        path = f"repos/{self.github.repository}/check-runs/{own['id']}"
        current = self.github.api(path)
        self.validate(current)
        if current["id"] != own["id"] or current["status"] != own["status"]:
            raise Refused("Superseded audit changed before retirement")
        if current["status"] == "completed":
            return
        if current["status"] != "in_progress" or current.get("conclusion") is not None or own.get("conclusion") is not None:
            raise Refused("Superseded audit is not pending")
        self.check = current
        self.complete({"status": "completed", "conclusion": "neutral",
                       "output": self.output("DCO audit superseded",
                                             f"Superseded by run {run}, attempt {attempt}. No certification issued.")},
                      retry=False)

    def authority(self):
        """Confirm this execution still owns its pending check.

        The listing reports newer executions and duplicates but can omit a check
        created seconds earlier, so the identified check is read directly.
        """
        check_id = self.check["id"]
        while True:
            identified = self.reconcile()
            if identified is None:
                try:
                    identified = self.github.api(f"repos/{self.github.repository}/check-runs/{check_id}")
                except APIError as error:
                    if error.status != 404 or not self.visibility_until:
                        raise
                    delay = next(self.visibility_delays, None)
                    transport = getattr(self.github, "transport", None)
                    until = min(self.visibility_until, getattr(transport, "deadline", self.visibility_until))
                    if delay is None or self.clock() + delay >= until:
                        self.visibility_until = 0
                        raise
                    self.sleep(delay)
                    continue
            self.validate(identified)
            if identified["id"] != check_id:
                raise Refused("Pending check identity was lost")
            self.visibility_until = 0
            return identified

    def start(self):
        existing = self.reconcile()
        if existing:
            self.check = existing
            return
        payload = {"name": AUDIT_NAME, "head_sha": self.sha, "external_id": self.external_id,
                   "status": "in_progress", "details_url": self.config.run_url,
                   "output": self.output("DCO certification in progress", f"Evaluating original commits against policy {POLICY_VERSION} and captured live PR contexts.")}
        try:
            self.check = self.github.api(f"repos/{self.github.repository}/check-runs", payload, "POST")
            if not isinstance(self.check, dict) or type(self.check.get("id")) is not int:
                raise APIError("Check creation returned an invalid response", ambiguous=True)
        except APIError as error:
            if not error.ambiguous:
                raise
            # Never replay a POST whose outcome is unknown.
            self.check = self.reconcile()
            if self.check is None:
                raise Refused("Check creation outcome is unknown; re-run certification to recover") from error
            return  # reconcile validated the identified check
        self.validate(self.check)
        # Only the exact new check with a verified creation response can lag.
        self.visibility_until = self.clock() + 30

    def completed(self, check, payload):
        self.validate(check)
        if check["id"] != self.check["id"]:
            raise Refused("Audit completion returned a different check identity")
        output = check.get("output")
        return (check.get("status") == "completed" and check.get("conclusion") == payload["conclusion"] and
                isinstance(output, dict) and all(output.get(key) == value for key, value in payload["output"].items()))

    def finish(self, conclusion, summary):
        self.authority()
        payload = {"status": "completed", "conclusion": conclusion,
                   "output": self.output("DCO certified" if conclusion == "success" else "DCO certification failed", summary)}
        self.complete(payload)

    def complete(self, payload, *, retry=True):
        path = f"repos/{self.github.repository}/check-runs/{self.check['id']}"
        for attempt in range(2):
            try:
                response = self.github.api(path, payload, "PATCH")
                try:
                    verified = self.completed(response, payload)
                except (Refused, AttributeError, TypeError):
                    verified = False
                if not verified:
                    raise APIError("Audit completion response is unverifiable", ambiguous=True)
                self.check = response
                return
            except APIError as error:
                if not error.ambiguous:
                    raise
                recovered = self.github.api(path)
                # A GET for the identified check must retain the complete identity
                # before any retry; malformed or contradictory authority refuses.
                if self.completed(recovered, payload):
                    self.check = recovered
                    return
                if not retry or attempt == 1:
                    raise Refused("Audit completion could not be confirmed") from error
                # One identified PATCH retry is idempotent. Reestablish current
                # execution authority rather than overwriting a newer publisher.
                self.authority()
