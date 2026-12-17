"""有界的聊天计算，不执行模型生成的代码。"""
import ast
import operator
import re
from datetime import date
from decimal import Decimal, DecimalException, Inexact, localcontext

_NUMBER = re.compile(r"(?:[0-9]{1,24}(?:\.[0-9]{0,24})?|\.[0-9]{1,24})")
_EXPR = re.compile(r"[0-9.+*/() \-]{1,160}")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_OPERATIONS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}


class CalculationError(ValueError):
    pass


def _number(node, text: str) -> Decimal:
    if isinstance(node, ast.Constant):
        literal = ast.get_source_segment(text, node) or ""
        if _NUMBER.fullmatch(literal):
            return Decimal(literal)
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        value = _number(node.operand, text)
        return -value if isinstance(node.op, ast.USub) else value
    elif isinstance(node, ast.BinOp) and type(node.op) in _OPERATIONS:
        result = _OPERATIONS[type(node.op)](_number(node.left, text), _number(node.right, text))
        if not result or -80 <= result.adjusted() <= 80:
            return result
        raise CalculationError("中间结果超出支持的数量级。")
    raise CalculationError("只接受十进制数字、括号和四则运算。")


def arithmetic(expression: str) -> str:
    if not isinstance(expression, str) or not _EXPR.fullmatch(expression):
        raise CalculationError("只接受有限长度的十进制四则表达式。")
    expression = expression.strip()
    try:
        tree = ast.parse(expression, mode="eval")
        if sum(1 for _ in ast.walk(tree)) > 65:
            raise CalculationError("表达式太复杂，请分步计算。")
        with localcontext() as ctx:
            ctx.prec = 100
            ctx.clear_flags()
            result = _number(tree.body, expression)
            rounded = ctx.flags[Inexact]
    except (SyntaxError, DecimalException, RecursionError):
        raise CalculationError("无法计算表达式，请检查格式或是否除以零。") from None
    return ("约 " if rounded else "") + format(result, "f")


def days_between(start: str, end: str) -> int:
    if not all(isinstance(value, str) and _DAY.fullmatch(value) for value in (start, end)):
        raise CalculationError("日期必须使用 YYYY-MM-DD 格式。")
    try:
        return (date.fromisoformat(end) - date.fromisoformat(start)).days
    except ValueError:
        raise CalculationError("日期无效。") from None
