from elspeth_lints.rules.supply_chain_dependency_licence_allowlist.rule import DependencyLicenceAllowlistRule


class FixtureRule(DependencyLicenceAllowlistRule):
    def analyze(self, tree, file_path, context):
        return self.analyze_repository(context.root, f"root={context.root / 'site-packages'}")


RULE = FixtureRule()
