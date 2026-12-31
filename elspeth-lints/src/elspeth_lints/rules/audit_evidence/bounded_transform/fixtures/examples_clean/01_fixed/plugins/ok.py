from elspeth.contracts import TransformResult


def process(row):
    return TransformResult.success(row, success_reason={"action": "passthrough"})
