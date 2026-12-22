"""Original-commit certification for trusted GitHub Actions callers."""
POLICY_VERSION = "3"
GATE_CONTEXT = "DCO-owned"
AUDIT_NAME = "DCO audit"
# Checks and status listings may lag a successful creation.
SETTLE_DELAYS = (1, 2, 4, 8)


class Refused(RuntimeError):
    """Evidence cannot support certification."""


class Draft(Refused):
    """No publication is permitted after observing a draft."""


class Obsolete(Refused):
    """A newer execution or changed generation superseded this invocation."""


class Superseded(Obsolete):
    """A newer publisher was observed. Retirement requires independent proof."""
