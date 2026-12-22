from elspeth.contracts import TransformResult as Outcome


def process(row, response):
    return Outcome.error({"reason": "invalid", "value": response.json()})
