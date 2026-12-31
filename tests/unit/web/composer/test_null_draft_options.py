"""Visit every registered plugin option with an explicit null in the draft."""

from dataclasses import replace

from elspeth.plugins.infrastructure.manager import get_shared_plugin_manager
from elspeth.web.composer.advisor_context import summarize_pipeline_for_advisor
from elspeth.web.composer.yaml_generator import generate_public_yaml
from elspeth.web.dependencies import create_catalog_service
from tests.unit.web.composer.test_applied_component_echo import _empty_state, _run
from tests.unit.web.composer.test_proposal_change_lines import SENTENCE
from tests.unit.web.composer.test_set_pipeline_candidate import _linear_args


def test_every_option_can_be_read_as_null(tmp_path, subtests):
    catalog = create_catalog_service()
    built = _run("set_pipeline", _linear_args(tmp_path), _empty_state())
    assert built.success
    state = built.updated_state
    seen = set()
    manager = get_shared_plugin_manager()
    registered = {"source": manager.get_sources(), "transform": manager.get_transforms(), "sink": manager.get_sinks()}
    for kind, plugin in ((kind, plugin) for kind, classes in registered.items() for plugin in classes):
        # Flatten all schema variants before Composer filters out batch-only restrictions.
        for option in catalog._extract_config_fields(plugin.get_config_schema()):
            key = (kind, plugin.name, option.name)
            seen.add(key)
            with subtests.test(case=key):
                options = {option.name: None}
                if kind == "source":
                    draft = replace(state, sources={"source": replace(state.sources["source"], plugin=plugin.name, options=options)})
                elif kind == "sink":
                    draft = replace(state, outputs=(replace(state.outputs[0], plugin=plugin.name, options=options),))
                else:
                    assert kind == "transform"
                    draft = replace(state, nodes=(replace(state.nodes[0], plugin=plugin.name, options=options),))
                # An invalid configuration can have validation errors. The draft
                # still needs to be inspectable, reviewable and exportable.
                draft.validate()
                assert summarize_pipeline_for_advisor(draft)
                assert SENTENCE.with_changes("set_pipeline", state, draft).changes
                assert generate_public_yaml(draft)
    assert ("transform", "passthrough", "required_input_fields") in seen
    assert ("transform", "batch_stats", "required_input_fields") in seen
    print("Registry options exercised", len(seen))
