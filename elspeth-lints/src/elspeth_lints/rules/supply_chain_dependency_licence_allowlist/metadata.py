"""Metadata for the Python dependency licence policy rule."""

from elspeth_lints.core.protocols import Category, RuleMetadata, RuleScope, Severity

RULE_ID = "supply_chain.dependency-licence-allowlist"
CONFIG_PATH = "config/cicd/dependency_licences.yaml"
ENVIRONMENTS_VARIABLE = "ELSPETH_LICENCE_ENVIRONMENTS"
RULE_METADATA = RuleMetadata(
    id=RULE_ID,
    name="Python dependency licence allowlist",
    description="Check installed distribution licence metadata against the policy for each audit environment.",
    severity=Severity.ERROR,
    category=Category.MANIFEST,
    cwe=("CWE-1357",),
    scope=RuleScope.WHOLE_REPO,
    path_filter=r"^config/cicd/dependency_licences\.yaml$",
    examples_violation_count=1,
    examples_clean_count=1,
)
