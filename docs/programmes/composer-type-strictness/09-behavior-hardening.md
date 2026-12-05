# Composer behavior hardening implementation plan

Build on `impl/393-composer-types` at `2e6a1382` (release 0.8.21). The goal is to detect mistakes where ELSPETH owns a decision and to preserve existing Web, MCP, provider, proposal and storage behavior. Implement the slices in order. On each parent, capture affected behavior first, commit the slice and have a separate reviewer check it before advancing.

## Acceptance for every slice

- Run the worktree's Python 3.14, strict mypy (`.venv/bin/python -m mypy src/ elspeth-lints/src/`), Ruff, and the contracts gate (`.venv/bin/python -m scripts.check_contracts --write-census`, inspect the diff, then rerun without the option). Keep whitelist entries synchronized. Reductions count only for actual mapping retirements. An honest wider leaf or a closed enum may have a zero or positive delta. Explain each change.
- Record a negative type probe or behavioral counterexample and its positive control. Exercise the real production interface. No suppression or cast may stand in for admission. Compare the same parity fixtures on the parent and final SHA. Preserve authored field order, presence, omission, refusal messages, error ordering, canonical audit JSON, output hashes and legacy replay.
- Inspect all call sites including direct Python calls, storage and redaction projections, test doubles and MCP. Run relevant pytest modules serially and check public schemas, examples and gates that inspect source. Record exact commit, commands, findings and fixes. Run integrated verification on the frozen tip, distinguishing pre-existing failures by exact node and matching failure.
- Review especially permissive historical reads, direct duck-typed mappings, StrEnum values meeting exact-str checks, rejected decisions that carry evidence, and route omission with an existing value.

## 1. Sound historical writer

- [ ] Pin direct read/write, persisted-record conversion and proposal restore of integer metadata name and null description. Pin a numeric source plugin and investigate every unchecked leaf in the writer, including version, nodes, edges, outputs, options and trigger. Capture nested containers, key order, omissions and hash using the existing state and proposal fixtures.
- [ ] In `contracts/composer_state.py` type the emitted keys and proven container structure. Expose unchecked leaves as opaque values where direct ingress permits non-JSON Python values. Retain stronger records only when their producer establishes their invariants. Trace `CompositionState.to_dict` in `web/composer/state.py`, its children and the projections and consumers in `pipeline_proposal.py`. An exact serialization round trip establishes equality, not string types. Do not introduce runtime coercion or stricter admission. Preserve direct lookup and construction behavior.
- [ ] Mypy must reject calling `.upper()` on historical metadata name or source plugin through the ordinary writer. Verify ordinary read, state_from_record, authority creation/restoration and writer hashes. Verify valid typed-section access still works. Cover `test_state_serialisation_contract.py`, `test_converters.py` and owned authority tests.

## 2. Planner decisions

- [ ] Inventory `finish_attempt` calls, including exception paths and dynamic values. Replace phase, outcome and led_to parameters in `web/composer/pipeline_planner.py` with their exact enums from `contracts/composer_planner_audit.py`; carry members through internal callers. Trace planner_code and convert owned codes at their source or proven admission boundary; preserve the separate rejection-code vocabulary.
- [ ] Keep runtime invariant checks where untyped calls already encounter them. Serialize enum values explicitly wherever plain strings are observable. Preserve cancelled attempts, active-attempt clearing, totals and logs. Test hatch + arg_error + terminal and exception finalization. A raw typo and swapped phase/outcome must fail strict mypy; the proper members must pass. Exercise planner audit contracts, coordinator and planner failure suites.

## 3. Private planner candidates

- [ ] Trace `PrivatePlannerCandidate` constructor, `BufferingRecorder.settle_private_candidate`, planner callers and all private evidence/storage projections. Capture received_not_dispatched, candidate_evaluation_started, accepted, rejected, and arg_error including existing optional result bytes.
- [ ] Define one closed internal vocabulary. Encode result-bearing versus payload-free decisions where producers guarantee them. Use an exhaustive projection to legacy status/result fields. Preserve identity checks, locks, replacement order and privacy. Do not turn evidence of a status vocabulary into a new transition policy. Probe an unknown status and a contradictory status/result combination. Exercise success, refusal, early interruption and audit storage.

## 4. Failure-route intent

- [ ] In `tools/_common.py` model omitted, explicit null, and supplied text as distinct alternatives. Derive the choice at the existing Pydantic field-presence check or raw key membership. Remove the independently settable supplied/value pair from the core. Represent the resolved choice as discard or an open named destination and project to the existing string where the consumer expects it.
- [ ] Migrate sources, outputs, transforms, sessions, YAML importer and required controls together. Preserve stripping, prior-value fallback, explicit-null/blank refusal, source-specific access and graph eligibility checks. Cover each of omitted/null/blank/discard/named against both new and existing components, plus missing previous and existing whitespace-padded choices. Compare strict/flat Web/MCP and YAML behavior. Verify accepted values and exact error text; reject invalid call forms statically. Keep set_pipeline's raw presence and transcript behavior.

## 5a. Read-only admitted arguments

- [ ] Split `tools/generation.py` registration handler from the `get_plugin_assistance` core. The handler performs the same Pydantic admission at the same point; the core accepts `GetPluginAssistanceArgumentsModel`. Carry its existing PluginKind through selection, policy and catalog. Retain open names and optional plugin-defined issue codes. Preserve refusal order and the declaration's JSON schema. A raw dict passed directly to the core must fail mypy. Test all three plugin kinds through dispatch, invalid arguments and unavailable selections.

## 5b. Read-only result family

- [ ] Type the seven-key assistance producer and three-key example producer using the existing plugin assistance contract for the example input. Preserve the before/after open configuration, absence, output container shapes and order. Trace `tools/_generation_responses.py` and discovery cache; reuse the selected parse/encode contract and keep redaction separate. Test populated, absent and issue-specific assistance, policy refusals, direct Web/MCP output and cache readmission. A misspelled producer key or invalid value must fail mypy.

## 6. Remaining restored sections

- [ ] Narrow source, node, edge and output in that order, one independently checked change per section. Inspect each `from_dict` and all direct callers. Keep the raw input broad where it truly is unvalidated. Form an owned record or pass named extracted values immediately after the existing lookups and normalization. Carry proven types to downstream consumers; use opaque leaves for unvalidated values. Preserve actual direct inputs, mapping behavior, key access order, failure types and coalesce/row-union normalization. A blanket conversion from dict to Mapping or a cast earns no credit.
- [ ] For each section cover canonical writer→reader→writer, absent keys, explicit nulls, extra keys, misleading scalar types and first failure when multiple fields are malformed. Include supported singular/plural source precedence, node branch forms, nullable edge fields and output failure routes. Check ordinary reader, persisted converter and proposal guard, including refusal with no state/event change. Record a section-specific static mistake now caught, actual census effect, and rerun existing hash fixtures.

Release review compares the complete stack to 2e6a1382, the independent per-slice reviews, and the current state bytes against the .21 historical examples. Keep the work local on the implementation branch.

### Storage review refinements

Exercise non-string source-map keys, scalar options/trigger/routes, opaque fork/branch entries and a direct state version of True or 1.5. Explicitly distinguish the proposal entry point's exact integer version check. Inspect `owned_composition_state_execution_arguments_from_restored` and the renamed output sink_name as consumers of unchecked leaves. Test an unsafe scalar operation through each exposed projection, including renamed outputs. A narrow authored projection needs independent evidence for its fields. Preserve the known list or dict shape only when the operation actually builds it.

Run `test_spec_from_dict_reads_exactly_its_dataclass_fields` for every reader edit; preserve or strengthen its proof when moving extraction. Exercise the direct `NodeSpec.from_dict(dict(n))` caller in pending interpretation. A tracing mapping must see the original first lookup/failure, especially fork_to/branches and early node_type for nodes. Test empty plural plus valid singular separately in CompositionState.from_dict and state_from_record. Pin direct field extraction and post-extraction use individually for all four readers.

### Behavior review refinements

Trace `BufferingRecorder` construction, including the six-argument default private candidate. A rejected terminal-feedback projection and a rejected full result carry different canonical bytes. The arg_error variant carries allowlisted feedback. Assert both rejection projections and plain status strings on private readout. Test inherited default, running and accepted candidates without a result.

Retire the paired parameters in the nested set_pipeline required-choice helper too. Pin gate null clearing to fail-fast, splice/identity preservation versus full replacement, and duplicate YAML route spellings after trimming using the existing explicit failure-choice tests. Record editor/model diagnostics on each refusal before changing the core.

Remove the local `plugin_cls: Any` escape in plugin assistance; retain the typed shared hooks across source, transform and sink protocol classes. Follow the types through project_agent_assistance. A typo in the plugin record member must be rejected. Keep schema lookup before manager selection. Use returned plugin name/issue code for populated results and input values for the absence projection, as the parent does.
