from elspeth.plugins.infrastructure.results import TransformResult


def process(row, response):
    result = TransformResult.success(row, success_reason={"action": "enriched", "metadata": {}})
    result.success_reason["metadata"].update(response.json())
    return result
