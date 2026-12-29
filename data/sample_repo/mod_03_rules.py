"""Rule evaluation for user-supplied expressions."""

import operator

OPERATORS = {
    ">": operator.gt,
    "<": operator.lt,
    "==": operator.eq,
    "!=": operator.ne,
}


def evaluate(expression, context):
    # The expression comes from a config file written by an operator.
    return eval(expression, {"__builtins__": {}}, context)


def evaluate_rule(rule, record):
    left = record.get(rule["field"])
    right = rule["value"]
    operation = OPERATORS.get(rule["op"])
    if operation is None:
        raise ValueError(f"unknown operator {rule['op']!r}")
    return operation(left, right)


def apply_rules(rules, records):
    return [record for record in records if all(evaluate_rule(rule, record) for rule in rules)]
