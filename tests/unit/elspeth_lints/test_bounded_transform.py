"""Bounded-transform lint controls and independent shipped handoff inventory."""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path

import pytest

from elspeth_lints.core.cli import _run_check
from elspeth_lints.core.protocols import Finding, RuleContext
from elspeth_lints.core.registry import RuleRegistry
from elspeth_lints.rules.audit_evidence.bounded_transform import RULE
from elspeth_lints.rules.audit_evidence.bounded_transform.rule import inspect_root, inspect_tree


def test_registered_bounded_transform() -> None:
    registry = RuleRegistry()
    registry.load_builtin_rules()
    assert registry.get("audit_evidence.bounded_transform") is RULE


def _check(source: str) -> list[Finding]:
    tree = ast.parse("from elspeth.contracts import TransformResult as R\n" + source)
    return list(RULE.analyze(tree, Path("plugins/probe.py"), RuleContext(root=Path("."))))


@pytest.mark.parametrize(
    "source",
    [
        "R.error({'reason': 'invalid', 'value': response.json()})",
        "R.success(row, success_reason={'action': 'ok', 'metadata': {'raw': row[x]}})",
        "R.success_multi(rows, success_reason={'action': 'ok', 'fields_added': sorted(headers)})",
        "R.success_empty(success_reason={'action':'ok'}, context_after=pool)",
        "R('error', None, raw)",
        "R.error(**kw)",
        "R.unchecked(row, success_reason={'action':'ok'})",
        "R.error({'reason':'x','__evidence_redacted__': 0})",
        "R.error({'reason':'x','duplicate': 0, 'duplicate': 1})",
        "from .result import TransformResult as Alias\nAlias.error(raw)",
        "def make() -> 'TransformErrorReason':\n    return response.json()",
        "f = result.success_reason['metadata'].update\nf(raw)",
        "R.error({'reason':'x', 'code': CONFIG})",
        "R.error({'reason':'x', 'values': [x for x in response]})",
        "bad = R.error\nbad(raw)",
        "bad = partial(R.error, raw)\nbad()",
        "bad = [R.error]\nbad[0](raw)",
        "bad = R.success\nbad(row, success_reason=raw)",
        "raise_if_invalid = response\nresult.reason |= raise_if_invalid",
        "X = R\nX.error(raw)",
        "import elspeth.contracts as c\nc.TransformResult.error(raw)",
        "from elspeth.contracts.errors import TransformErrorReason as Reason\nReason(reason='bad', value=raw)",
        "from elspeth.contracts.errors import TransformSuccessReason\ns: TransformSuccessReason = {'action': raw}",
        "def make() -> TransformErrorReason:\n    return {'reason': input_value}",
        "R.error(cast(TransformErrorReason, response.json()))",
        "R.error({'reason':'bad', **details})",
        "R.error({'reason':'bad','field': excerpt_text(response.json())})",
        "R.error({'reason':'bad','field': describe_value(row)})",
        "R.error({'reason':'bad','field': str(response)[:200]})",
        "R.error({'reason':'bad','value': 9007199254740992})",
        "R.error({'reason':'bad','value': 1e999})",
        r"R.error({'reason':'bad','value': '\ud800'})",
        "m = {'reason': 'bad'}\nm.update(details)\nR.error(m)",
        "m = {'action':'ok'}\nR.success(row, success_reason=m)\nm['metadata'] = raw",
        "result.reason['later'] = response",
        "result.success_reason['metadata'].update(response)",
        "result.success_reason.get('metadata').update(response)",
        "result.reason.get('rows')[0]['raw'] = response",
        "result.context_after = pool",
        "m = result.reason\nm['later'] = raw",
    ],
)
def test_unproved_or_mutated_evidence_is_reported(source: str) -> None:
    findings = _check(source)
    assert findings
    assert all(finding.file_path == "plugins/probe.py" for finding in findings)


def test_fixed_evidence_and_non_result_calls_are_clean() -> None:
    assert (
        _check("""
R.success(row, success_reason={'action':'passthrough'})
R.error(reason={'reason':'empty_batch'}, retryable=False)
R.success_multi(rows, success_reason={'action':'split','metadata':{'count': 5}})
R.success_empty(success_reason={'action':'filtered'}, context_after=None)
reason: TransformErrorReason = {'reason':'empty_batch'}
optional: TransformErrorReason | None = None
def build() -> TransformErrorReason:
    return {'reason':'empty_batch'}
other.error(response.json())
if result.reason is not None:
    print(result.reason['reason'])
""")
        == []
    )


@pytest.mark.parametrize(
    "body",
    [
        "return R.error({'reason': CODE, 'cause': 'missing' if unknown else 'empty'})",
        "reason = {'reason': CODE}\nreason['count'] = 3\nreturn R.error(reason)",
        "fields = ['first', CODE]\nreturn R.success(row, success_reason={'action':'ok','fields_added':fields})",
        "data = {'count': 1}\ninfo = {'action':'ok'}\ninfo['metadata'] = data\nreturn R.success(row, success_reason=info)",
        "return R.error({'reason':CODE, 'count':len((row, unknown))})",
        "for i in range(4):\n    return R.error({'reason':CODE, 'row_index': i})",
        "for i, value in enumerate([row, unknown]):\n    return R.error({'reason':CODE, 'row_index':i})",
        "if type(index) is int and 0 <= index < 9007199254740992:\n    return R.error({'reason':CODE, 'row_index':index})",
        "count = len(rows)\nif count <= 4096:\n    return R.error({'reason':CODE, 'count':count})",
    ],
)
def test_closed_local_assembly_and_bounded_scalars(body: str) -> None:
    import textwrap

    source = "CODE: Final = 'invalid'\ndef unrelated(CODE):\n    return CODE\ndef process(row, rows, index):\n"
    assert _check(source + textwrap.indent(body, "    ")) == []


@pytest.mark.parametrize(
    "body",
    [
        "m={'reason':'x'}\nm['extra']=raw\nreturn R.error(m)",
        "m={'reason':'x'}\nif condition:\n    m['extra']=raw\nreturn R.error(m)",
        "m={'reason':'x'}\nother=m\nother['x']=raw\nreturn R.error(m)",
        "m={'reason':'x'}\nother(m)\nreturn R.error(m)",
        "m={'reason':'x'}\nm['extra']=1\nm['extra']=raw\nreturn R.error(m)",
        "m={'reason':'x'}\nr=R.error(m)\nm['extra']=raw\nreturn r",
        "m={'reason':'x'}\nm.update(raw)\nreturn R.error(m)",
        "m={'reason':'x'}\nif condition:\n    m=raw\nreturn R.error(m)",
        "m={'reason':'x'}\ndef late():\n    m['late']=raw\nreturn R.error(m)",
        "m={'action':'x','metadata':{}}\nm['metadata']['later']=raw\nreturn R.success(row,success_reason=m)",
        "m={'action':'x'}\nfields=[]\nm['fields_added']=fields\nfields.append(raw)\nreturn R.success(row,success_reason=m)",
        "return R.error({'reason':'x','count':len(rows)})",
        "len = fake\nreturn R.error({'reason':'x','count':len([row])})",
        "if type(index) is int and 0 <= index < 9007199254740993:\n    return R.error({'reason':'x','row_index':index})",
        "if type(index) is int and 0 <= index <= 100:\n    index=raw\n    return R.error({'reason':'x','row_index':index})",
        "if type(index) is int and 0 <= index <= 100:\n    pass\nelse:\n    return R.error({'reason':'x','row_index':index})",
        "if type(index) is int and 0 <= index <= 100:\n    pass\nreturn R.error({'reason':'x','row_index':index})",
        "if 0 <= index < 10:\n    return R.error({'reason':'x','row_index':index})",
        "for i in range(9007199254740993):\n    return R.error({'reason':'x','row_index':i})",
        "for i, item in enumerate(rows):\n    return R.error({'reason':'x','row_index':i})",
        "for i in range(2):\n    i=raw\n    return R.error({'reason':'x','row_index':i})",
        "return R.error({'reason':'x', **sample_row_errors(('bad', indices))})",
        "return R.error({'reason': 'a' if flag else raw})",
    ],
)
def test_unresolved_local_paths_stay_visible(body: str) -> None:
    import textwrap

    assert _check("def process(row, rows, index: int):\n" + textwrap.indent(body, "    "))


@pytest.mark.parametrize(
    "source",
    [
        "CODE = 9007199254740992",
        "CODE = ['x']",
        "CODE = 'x'\nCODE = response",
        "CODE = 'x'\nif condition:\n    CODE = response",
        "CODE = 'x'\nfrom plugin import CODE",
        "CODE = 'x'\ndef change():\n    global CODE\n    CODE = raw",
        "CODE = 'x'\nfrom plugin import *",
    ],
)
def test_unproven_module_values_are_rejected(source: str) -> None:
    assert _check(source + "\ndef process():\n    return R.error({'reason':CODE})")


def test_shadowed_constant_does_not_contaminate_siblings() -> None:
    findings = _check("""
CODE = "invalid"
def safe():
    return R.error({'reason':CODE})
def unsafe(CODE):
    return R.error({'reason':CODE})
""")
    assert [f.line for f in findings] == [7]


@pytest.mark.parametrize(
    "source",
    [
        "from elspeth.contracts.evidence_excerpt import evidence_count as size\nR.error({'reason':'bad','batch_size':size(len(rows))})",
        "import elspeth.contracts.evidence_excerpt as ev\nR.error({'reason':'bad','query_index':ev.evidence_index(value=2)})",
        "from elspeth.contracts import evidence_excerpt as ev\nR.success(row,success_reason={'action':'ok','queries_completed':ev.evidence_count(len(entries))})",
        "import elspeth.contracts.evidence_excerpt\nR.error({'reason':'bad','field':elspeth.contracts.evidence_excerpt.evidence_field(field=name)})",
        "from elspeth.contracts.evidence_excerpt import describe_value as describe\nR.error({'reason':'bad','response':describe('key',str,response.json(),row_index=0)})",
        "from elspeth.contracts.evidence_excerpt import evidence_fields\nR.error({'reason':'bad','response':evidence_fields(sorted(normalized))})",
        "from elspeth.contracts.evidence_excerpt import evidence_fields\nR.success(row,success_reason={'action':'ok','metadata':{'field_sample':evidence_fields(['a', name])}})",
        "from elspeth.contracts.evidence_excerpt import excerpt_text as clean\ndef process(text):\n    if type(text) is str:\n        return R.error({'reason':'bad','message':clean(text)})",
        "from elspeth.contracts.evidence_excerpt import excerpt_text\ndef other(excerpt_text): pass\nR.error({'reason':'bad','body_preview':excerpt_text(value='bounded')})",
        "from elspeth.contracts.evidence_excerpt import evidence_count\ndef f():\n    data = {'reason':'bad'}\n    data['count'] = evidence_count(len(rows))\n    return R.error(data)",
        "from elspeth.contracts.evidence_excerpt import evidence_type\nR.error({'reason':'bad','actual_type':evidence_type(row)})",
        "from elspeth.contracts.evidence_excerpt import evidence_type_name\nR.error({'reason':'bad','actual_type':evidence_type_name(name=label)})",
        "from elspeth.contracts.evidence_excerpt import evidence_count\ns: TransformSuccessReason = {'action':'ok','metadata':{'count':evidence_count(len(rows))}}",
        "from elspeth.contracts.evidence_excerpt import evidence_count\ndef make() -> 'TransformSuccessReason':\n    return {'action':'ok','queries_completed':evidence_count(len(entries))}",
    ],
)
def test_owned_diagnostic_helpers_only_in_matching_positions(source: str) -> None:
    assert _check(source) == []


@pytest.mark.parametrize(
    "source",
    [
        "R.error({'reason':'bad', 'query_index':ev.evidence_count(len(rows))})",
        "R.error({'reason':'bad', 'count':ev.evidence_index(1)})",
        "s: TransformSuccessReason = {'action':'ok','field':ev.evidence_field('x')}",
        "def f() -> TransformSuccessReason | TransformErrorReason:\n    return {'reason':'bad','field':ev.evidence_field('x')}",
        "def f() -> TransformSuccessReason:\n    return {'action':'ok','response':ev.describe_value('x',str,row)}",
        "R.error({'reason':'bad','actual_type':ev.evidence_type_name(value=label)})",
        "R.error({'reason':'bad','field':ev.evidence_type(row)})",
        "def change():\n    ev.evidence_count=other\nR.error({'reason':'bad','count':ev.evidence_count(2)})",
        "def change():\n    import elspeth.contracts.evidence_excerpt as local\n    local.evidence_count=other\nR.error({'reason':'bad','count':ev.evidence_count(2)})",
        "def change():\n    global ev\n    ev.evidence_count=other\nfrom elspeth.contracts.evidence_excerpt import evidence_count\nR.error({'reason':'bad','count':evidence_count(2)})",
        "import elspeth.contracts.evidence_excerpt as d, rogue as d\nR.error({'reason':'bad','count':d.evidence_count(2)})",
        "R.error({'reason':'bad', 'count':ev.evidence_count(response.json())})",
        "R.error({'reason':'bad', 'count':ev.evidence_count(True)})",
        "R.error({'reason':'bad', 'count':ev.evidence_count(-1)})",
        "R.error({'reason':'bad', 'count':ev.evidence_count(9007199254740992)})",
        "R.error({'reason':'bad', 'count':ev.evidence_count(**args)})",
        "R.error({'reason':'bad', 'count':ev.evidence_count(0, value=1)})",
        "R.error({'reason':ev.excerpt_text('bad')})",
        "R.error({'reason':'bad','flight_id':ev.excerpt_text('doc')})",
        "R.error({'reason':'bad','field':ev.excerpt_text('doc')})",
        "R.error({'reason':'bad','message':ev.excerpt_text(response.json())})",
        "R.error({'reason':'bad','response':ev.describe_value('x',str,row,row_index=-1)})",
        "R.error({'reason':'bad','response':ev.describe_value('x',str,row,details=raw)})",
        "R.error({'reason':'bad','response':ev.evidence_fields(response.json())})",
        "R.error({'reason':'bad', **ev.describe_value('x',str,row)})",
        "R.success(row,success_reason={'action':'ok','fields_added':ev.evidence_fields(['x'])})",
        "R.success(row,success_reason={'action':'ok','metadata':{'quarantined_indices':[ev.evidence_index(0)]}})",
        "R.success(row,success_reason={'action':'ok','metadata':{'bucket_region_verification':{'field':ev.evidence_field('f')}}})",
        "R.error({'reason':'bad','count':ev.evidence_count(len(rows)),'other':raw})",
        "ev.evidence_count = fake\nR.error({'reason':'bad','count':ev.evidence_count(2)})",
        "alias = ev\nalias.evidence_count = fake\nR.error({'reason':'bad','count':ev.evidence_count(2)})",
        "ev = fake\nR.error({'reason':'bad','count':ev.evidence_count(2)})",
        "def f(ev):\n    return R.error({'reason':'bad','count':ev.evidence_count(2)})",
        "def f():\n    if flag:\n        ev = fake\n    return R.error({'reason':'bad','count':ev.evidence_count(2)})",
        "def f(len):\n    return R.error({'reason':'bad','count':ev.evidence_count(len(rows))})",
        "def f(text: str):\n    return R.error({'reason':'bad','message':ev.excerpt_text(text)})",
        "def f(text):\n    if type(text) is str:\n        text = raw\n        return R.error({'reason':'bad','message':ev.excerpt_text(text)})",
        "from rogue import evidence_count\nR.error({'reason':'bad','count':evidence_count(2)})",
        "from elspeth.contracts.evidence_excerpt import evidence_count as safe\nsafe=other\nR.error({'reason':'bad','count':safe(2)})",
        "def f():\n    d={'reason':'bad','response':ev.evidence_fields(['a'])}\n    d['response']['fields'].append(raw)\n    return R.error(d)",
    ],
)
def test_unproved_helper_or_diagnostic_destination_is_rejected(source: str) -> None:
    assert _check("import elspeth.contracts.evidence_excerpt as ev\n" + source)


def _batch_checks(body: str) -> list[Finding]:
    import textwrap

    return _check(
        "import elspeth.contracts.evidence_excerpt as ev\ndef f(rows, missing, raw, number: int):\n" + textwrap.indent(body, "    ")
    )


@pytest.mark.parametrize(
    "body",
    [
        "return R.error({'reason':'bad','skipped_count':ev.evidence_count(len(rows)+len(missing))})",
        "n=len(rows)\nreturn R.error({'reason':'bad','valid_count':ev.evidence_count(n)})",
        "n=ev.evidence_count(len(rows))\nreturn R.success(row,success_reason={'action':'ok','metadata':{'quarantined_count':n}})",
        "return R.error({'reason':'bad','collisions_omitted':ev.evidence_count(len(missing))})",
        "return R.error({'reason':'bad','rows_skipped':ev.evidence_count(len(missing))})",
        "return R.success(row,success_reason={'action':'ok','metadata':{'quarantined_omitted':ev.evidence_count(1)}})",
        "name=ev.evidence_field(raw)\nreturn R.error({'reason':'bad','group_by':name})",
        "m={'reason':'bad'}\nif raw is not None:\n    m['group_by']=ev.evidence_field(raw)\nreturn R.error(m)",
        "if raw:\n    m: TransformErrorReason={'reason':'bad','batch_size':ev.evidence_count(len(rows))}\n    return R.error(m)",
        "for row in rows:\n    if row:\n        check(row)\n        m={'reason':'bad','field':ev.evidence_field(row)}\n        return R.error(m)",
        "for i, row in enumerate(rows):\n    return R.error({'reason':'bad','row_errors':[{'row_index':ev.evidence_index(i),'reason':'invalid'}]})",
        "for i, row in enumerate(rows):\n    return R.error({'reason':'bad','response':ev.describe_value('f',str,row,row_index=i)})",
        "return R.error({'reason':'bad','skipped_non_finite_indices':[ev.evidence_index(0)]})",
        "return R.error({'reason':'bad','expected':ev.evidence_type(raw),'actual_type':ev.evidence_type_name(label)})",
        "return R.error({'reason':'bad','error':f'expected {ev.evidence_type(rows)}, received {ev.evidence_type(raw)}'})",
        "return R.error({'reason':'bad','expected':f'at most {ev.evidence_count(len(rows))} rows'})",
        "if type(raw) is str:\n    return R.error({'reason':'bad','expected':ev.excerpt_text(raw)})",
        "return R.error({'reason':'bad','response':ev.evidence_fields(sorted(names))})",
    ],
)
def test_batch_helper_provenance(body: str) -> None:
    assert _batch_checks(body) == []


@pytest.mark.parametrize(
    "body",
    [
        "return R.error({'reason':'bad','count':ev.evidence_count(len(rows) + raw)})",
        "return R.error({'reason':'bad','count':len(rows) + len(missing)})",
        "return R.error({'reason':'bad','count':ev.evidence_count(len(rows) - len(missing))})",
        "return R.error({'reason':'bad','count':ev.evidence_count(number)})",
        "return R.error({'reason':'bad','count':ev.evidence_count(raw.count)})",
        "n=len(rows)\nn=raw\nreturn R.error({'reason':'bad','valid_count':ev.evidence_count(n)})",
        "n=len(rows)\nreturn R.error({'reason':'bad','query_index':ev.evidence_index(n)})",
        "len=raw\nreturn R.error({'reason':'bad','skipped_count':ev.evidence_count(len(rows)+len(missing))})",
        "n=ev.evidence_count(len(rows))\nreturn R.error({'reason':'bad','field':n})",
        "name=ev.evidence_field(raw)\nreturn R.error({'reason':'bad','batch_id':name})",
        "m={'reason':'bad'}\nif raw:\n    m['group_by']=ev.evidence_field(raw)\nelse:\n    m['group_by']=raw\nreturn R.error(m)",
        "m={'reason':'bad'}\nif raw:\n    m['group_by']=ev.evidence_field(raw)\n    m['later']=raw\nreturn R.error(m)",
        "if raw:\n    m={'reason':'bad'}\n    m['later']=raw\n    return R.error(m)",
        "if raw:\n    m:TransformErrorReason={'reason':'bad'}\n    return R.error(retryable=(m:=raw),reason=m)",
        "if raw:\n    m:TransformErrorReason={'reason':'bad'}\n    return R.error(retryable=mutate(m),reason=m)",
        "m={'reason':'bad'}\nif raw:\n    m['field']=ev.evidence_field(raw)\nresult=R.error(m)\nif missing:\n    m['other']=raw\nreturn result",
        "for i, row in enumerate(*raw):\n    return R.error({'reason':'bad','row_errors':[{'row_index':ev.evidence_index(i)}]})",
        "for i, row in enumerate(rows):\n    return R.error({'reason':'bad','row_errors':[{'row_index':i}]})",
        "return R.error({'reason':'bad','row_errors':[{'row_index':ev.evidence_index(number)}]})",
        "return R.success(row, success_reason={'action':'ok','metadata':{'quarantined_indices':[ev.evidence_index(0)]}})",
        "if raw:\n    m={'reason':'bad'}\nelse:\n    m=raw\nreturn R.error(m)",
        "for i, row in enumerate(rows):\n    i=raw\n    return R.error({'reason':'bad','row_errors':[{'row_index':ev.evidence_index(i)}]})",
        "enumerate=raw\nfor i, row in enumerate(rows):\n    return R.error({'reason':'bad','row_errors':[{'row_index':ev.evidence_index(i)}]})",
        "for i, row in enumerate(rows, raw):\n    return R.error({'reason':'bad','row_errors':[{'row_index':ev.evidence_index(i)}]})",
        "return R.error({'reason':'bad','row_errors':{'[]':{'row_index':ev.evidence_index(0)}}})",
        "return R.error({'reason':'bad','error':f'{ev.evidence_type(raw)} {raw}'})",
        "return R.error({'reason':'bad','error':f'{ev.evidence_type(raw):999999}'})",
        "return R.error({'reason':'bad','error':f'{ev.evidence_type(raw)!r}'})",
        "return R.error({'reason':'bad','expected':ev.excerpt_text(str(response.json()))})",
        "sample=ev.evidence_fields(sorted(names))\nsample['fields'].append(raw)\nreturn R.error({'reason':'bad','response':sample})",
    ],
)
def test_batch_helper_insufficient_provenance(body: str) -> None:
    assert _batch_checks(body)


def test_batch_formatted_diagnostics_charge_utf8_and_owned_labels() -> None:
    from elspeth.contracts.credential_material import DEFAULT_CREDENTIAL_TRAVERSAL_POLICY as policy
    from elspeth.contracts.evidence_excerpt import _LABELS
    from elspeth_lints.rules.audit_evidence.bounded_transform.diagnostics import _TYPE_LABEL_BYTES

    assert max(len(label.encode()) for label, _ in _LABELS) <= _TYPE_LABEL_BYTES
    remaining = policy.max_string_bytes - _TYPE_LABEL_BYTES - 16
    prefix = "é" * (remaining // 2) + "x" * (remaining % 2)

    def check(extra: str) -> list[Finding]:
        return _batch_checks(
            "return R.error({'reason':'bad','error':f'" + prefix + extra + "{ev.evidence_type(raw)}{ev.evidence_count(len(rows))}'})"
        )

    assert check("") == []
    assert check("x")


def test_helper_records_consume_the_enclosing_node_budget() -> None:
    prefix = "import elspeth.contracts.evidence_excerpt as ev\n"
    sample = "ev.evidence_fields(sorted(names))"

    # Every sample may require all 512 labels plus its root, list and two counts.
    def check(extra: int) -> list[Finding]:
        padding = [[0] * 510 for _ in range(7)]
        padding[0].extend([0] * extra)
        return _check(prefix + "R.error({'reason':'bad','response':" + sample + ",'padding':" + repr(padding) + "})")

    assert check(0) == []
    assert check(1)


_SAMPLE_IMPORT = "from elspeth.plugins.transforms._batch_row_types import sample_row_errors as sample\n"


@pytest.mark.parametrize(
    "source",
    [
        "R.error({**sample(('missing_label', missing)), 'valid_count':0})",
        "def f():\n    reason: TransformErrorReason={**sample(('missing_value',indices),('non_finite_value',stats.indices)), 'cause':'empty'}\n    return R.error(reason)",
    ],
)
def test_direct_row_error_sample_is_bounded(source: str) -> None:
    assert _check(_SAMPLE_IMPORT + source) == []


@pytest.mark.parametrize(
    "source",
    [
        "R.error({**sample((cause, indices))})",
        "R.error({**sample(('made_up', indices))})",
        "R.error({**sample(*groups)})",
        "R.error({'reason':'bad', **sample(('missing_label',indices))})",
        "R.error({**sample(('missing_label',indices)), 'reason':'bad'})",
        "R.error({**sample(('missing_label',indices)), 'row_errors':[]})",
        "R.error({'row_errors_omitted':0, **sample(('missing_label',indices))})",
        "R.error({**sample(('missing_label',indices)), **sample(('missing_value',indices))})",
        "R.error({**sample(('missing_label',indices)), 'sibling':raw})",
        "R.error({'reason':'bad','response':{**sample(('missing_label',indices))}})",
        "R.success(row,success_reason={'action':'ok', **sample(('missing_label',indices))})",
        "sample = rogue\nR.error({'reason':'bad', **sample(('missing_label',indices))})",
        "from elspeth.contracts.evidence_excerpt import sample_row_errors as other\nR.error({'reason':'bad', **other(('missing_label',indices))})",
        "def f():\n    m=sample(('missing_label',indices))\n    m['row_errors'].append(raw)\n    return R.error({'reason':'bad', **m})",
    ],
)
def test_unproved_row_error_sample_stays_visible(source: str) -> None:
    assert _check(_SAMPLE_IMPORT + source)


def test_row_error_sample_uses_three_keys_and_full_width_of_records() -> None:
    def check(padding: object) -> list[Finding]:
        return _check(_SAMPLE_IMPORT + "R.error({**sample(('missing_value',indices)), " + repr(padding)[1:] + ")")

    keys = {str(n): 0 for n in range(509)}
    assert check(keys) == []
    assert check({**keys, "extra": 1})
    # Root, reason, list, 512 three-node records, omitted count, then padding.
    groups = {str(n): [0] * 510 for n in range(5)}
    assert check({**groups, "a": 0}) == []
    assert check({**groups, "a": 0, "b": 0})


def test_diagnostic_budgets_cover_the_owned_record_shapes() -> None:
    from typing import get_args

    from elspeth.contracts.credential_material import DEFAULT_CREDENTIAL_TRAVERSAL_POLICY as policy
    from elspeth.contracts.errors import TransformErrorReason
    from elspeth.contracts.evidence_excerpt import describe_value, evidence_fields
    from elspeth.plugins.transforms._batch_row_types import _BatchCause, sample_row_errors
    from elspeth_lints.rules.audit_evidence.bounded_transform import diagnostics

    assert TransformErrorReason.__annotations__.keys() >= diagnostics._COUNTS | diagnostics._INDICES | diagnostics._TEXT
    assert set(get_args(_BatchCause)) == diagnostics._BATCH_CAUSES
    assert set(describe_value("name", str, None)) == {"field", "expected", "found_type", "row_index"}
    width = policy.max_width
    fields = evidence_fields(["field"] * (width + 1))
    assert fields == {"fields": ["field"] * width, "fields_count": width + 1, "fields_omitted": 1}
    rows = sample_row_errors(("missing_label", range(width + 1)))
    assert rows == {
        "reason": "validation_failed",
        "row_errors": [{"row_index": index, "reason": "missing_label"} for index in range(width)],
        "row_errors_omitted": 1,
    }


def test_traversal_limits_follow_the_runtime_policy() -> None:
    from elspeth.contracts.credential_material import DEFAULT_CREDENTIAL_TRAVERSAL_POLICY as policy

    def check(payload: str) -> bool:
        return not _check("R.error({'reason':'bad','value':" + payload + "})")

    # Root mapping is depth zero. String sizes are UTF-8 bytes.
    for length, clean in [(policy.max_width, True), (policy.max_width + 1, False)]:
        assert check("[" + "0," * length + "]") is clean
    for levels, clean in [(policy.max_depth - 1, True), (policy.max_depth, False)]:
        assert check("[" * levels + "0" + "]" * levels) is clean
    for size, clean in [(policy.max_string_bytes, True), (policy.max_string_bytes + 1, False)]:
        assert check(repr("Ω" * (size // 2) + "a" * (size % 2))) is clean
    for total, clean in [(policy.max_nodes, True), (policy.max_nodes + 1, False)]:
        # Root, reason and list plus each sublist and its scalar members.
        remaining = total - 3
        groups = []
        while remaining:
            count = min(remaining - 1, policy.max_width)
            groups.append([0] * count)
            remaining -= count + 1
        assert check(repr(groups)) is clean


def test_exception_transport_is_not_a_result_write_but_its_handoff_is_checked() -> None:
    findings = _check("""
class ParseError(ValueError):
    def __init__(self, reason):
        self.reason = reason
        result.reason = reason
        self.reason['nested'] = raw
R.error(exc.reason)
""")
    assert sorted(f.line for f in findings) == [6, 7, 8]


def test_whole_tree_scan_is_scoped_to_plugins_and_reports_broken_sources(tmp_path: Path) -> None:
    scope = tmp_path / "src/elspeth/plugins"
    scope.mkdir(parents=True)
    (tmp_path / "src/elspeth/ignored.py").write_text("TransformResult.error(raw)")
    (scope / "broken.py").write_text("def oops(")
    (scope / "bad.py").write_text("TransformResult.error(raw)")
    (scope / "good.py").write_text("TransformResult.error({'reason':'empty_batch'})")
    for root in (tmp_path, tmp_path / "src", scope.parent, scope):
        assert sorted(Path(s.path).name for s in inspect_root(root) if s.problem) == ["bad.py", "broken.py"]


def test_cli_reports_one_diagnostic_per_invalid_source(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    (plugins / "syntax.py").write_text("def fail(")
    (plugins / "bad.py").write_bytes(b"\xff")
    (plugins / "unsafe.py").write_text("TransformResult.error(raw)")
    registry = RuleRegistry()
    registry.register(RULE)
    args = argparse.Namespace(
        rules=RULE.id, format="json", root=tmp_path, repo_root=None, allowlist_dir=None, files=None, fail_on_inert=False
    )
    assert _run_check(args, registry=registry) == 1
    findings = json.loads(capsys.readouterr().out)
    assert sorted(f["rule_id"] for f in findings) == [RULE.id, "parse-error", "read-error"]


def _independent_sites(tree: ast.Module) -> list[tuple[int, int, str]]:
    """Collect public handoffs without calling the checker's resolver or decision procedure."""
    sites = []
    types = {"TransformResult", "TransformSuccessReason", "TransformErrorReason"}
    aliases = {
        item.asname: item.name
        for statement in ast.walk(tree)
        if isinstance(statement, ast.ImportFrom)
        for item in statement.names
        if item.asname and item.name in types
    }
    fields = {"reason", "success_reason", "context_after"}
    called = {call.func for call in ast.walk(tree) if isinstance(call, ast.Call)}
    reason_names = types - {"TransformResult"}
    reason_names.update(name for name, target in aliases.items() if target != "TransformResult")

    def reason_annotation(expr: ast.expr) -> bool:
        return any(ast.unparse(part).split(".")[-1].strip("'") in reason_names for part in ast.walk(expr) if isinstance(part, ast.expr))

    def evidence_access(expr: ast.expr) -> bool:
        if isinstance(expr, ast.Subscript):
            return evidence_access(expr.value)
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute) and expr.func.attr == "get":
            return evidence_access(expr.func.value)
        return isinstance(expr, ast.Attribute) and expr.attr in fields

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            target = ast.unparse(node.func).split(".")
            target[0] = aliases.get(target[0], target[0])
            if (
                isinstance(node.func, ast.Attribute)
                and evidence_access(node.func.value)
                and node.func.attr
                in {"update", "setdefault", "append", "extend", "insert", "clear", "pop", "popitem", "remove", "__setitem__", "__ior__"}
            ):
                sites.append((node.lineno, node.col_offset, "mutation"))
            if target[-1] in types or (len(target) >= 2 and target[-2] == "TransformResult"):
                sites.append((node.lineno, node.col_offset, target[-1]))
                for kw in node.keywords:
                    if kw.arg == "context_after":
                        sites.append((kw.lineno, kw.col_offset, "context"))
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            if reason_annotation(node.annotation):
                sites.append((node.lineno, node.col_offset, "assignment"))
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.returns is not None:
            if reason_annotation(node.returns):
                sites.append((node.lineno, node.col_offset, "builder"))
        elif isinstance(node, ast.Subscript | ast.Attribute) and isinstance(node.ctx, ast.Store | ast.Del):
            if evidence_access(node):
                sites.append((node.lineno, node.col_offset, "write"))
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load) and node not in called:
            receiver = ast.unparse(node.value).split(".")[-1]
            if aliases.get(receiver, receiver) == "TransformResult":
                sites.append((node.lineno, node.col_offset, "escape"))
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            source = node.value
            target = ast.unparse(source).split(".") if isinstance(source, (ast.Name, ast.Attribute)) else [""]
            target[0] = aliases.get(target[0], target[0])
            if target[-1] in types or evidence_access(source) or (isinstance(source, ast.Attribute) and evidence_access(source.value)):
                sites.append((source.lineno, source.col_offset, "escape"))
    return sorted(sites)


def test_all_shipped_handoffs_are_inspected() -> None:
    from tests.helpers.tree_gate import iter_gate_sources

    root = Path(__file__).resolve().parents[3] / "src/elspeth"
    expected = sorted(
        (file.path.relative_to(root).as_posix(), *site)
        for file in iter_gate_sources(root / "plugins")
        for site in _independent_sites(file.tree)
    )
    actual = sorted((site.path, site.line, site.column, site.role) for site in inspect_root(root))
    assert expected
    assert actual == expected


def test_lost_success_or_assignment_detection_changes_the_inventory() -> None:
    tree = ast.parse("""
from elspeth.contracts import TransformResult
from elspeth.contracts import TransformResult as Outcome
from elspeth.contracts.errors import TransformErrorReason as Reason
Outcome.error(raw)
detail: Reason = raw
def alias_builder() -> Reason:
    return raw
TransformResult.error(raw)
TransformResult.success(row, success_reason=raw)
TransformResult.success_multi(rows, success_reason=raw)
TransformResult.success_empty(success_reason=raw, context_after=ctx)
TransformErrorReason(reason=raw)
TransformSuccessReason(action=raw)
TransformResult('error', None, raw)
reason: TransformErrorReason = raw
def builder() -> TransformErrorReason:
    return raw
result.reason['detail'] = raw
result.success_reason['metadata'].update(raw)
result.success_reason.get('metadata').update(raw)
indirect = partial(TransformResult.error, raw)
m = result.reason
""")
    expected = _independent_sites(tree)
    observed = list(inspect_tree(tree, "plugins/probe.py"))
    assert sorted((s.line, s.column, s.role) for s in observed) == expected
    assert all(s.problem for s in observed)
    for role in (
        "error",
        "success",
        "success_multi",
        "success_empty",
        "context",
        "TransformResult",
        "TransformErrorReason",
        "TransformSuccessReason",
        "assignment",
        "builder",
        "write",
        "mutation",
        "escape",
    ):
        assert sorted((s.line, s.column, s.role) for s in observed if s.role != role) != expected
