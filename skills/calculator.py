"""
skills/calculator.py — Spoken arithmetic ("what is 15 percent of 240").

Evaluation uses a tiny AST walker (numbers and + - * / % ** only, with size
limits) — no eval/sympify, so "9**9**9**9" can't hang the assistant.
"""

from __future__ import annotations

import ast
import math
import operator
import re

from skills.base_skill import BaseSkill

_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.Mod: operator.mod, ast.Pow: operator.pow, ast.USub: operator.neg, ast.UAdd: operator.pos}


def safe_eval(expr: str) -> float:
    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            left, right = ev(node.left), ev(node.right)
            if isinstance(node.op, ast.Pow) and (abs(right) > 100 or abs(left) > 1e6):
                raise ValueError("number too large")
            return _OPS[type(node.op)](left, right)
        if isinstance(node, ast.UnaryOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](ev(node.operand))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "sqrt" and len(node.args) == 1:
            return math.sqrt(ev(node.args[0]))
        raise ValueError("unsupported expression")
    return ev(ast.parse(expr, mode="eval"))


_WORDS = [(r"\bplus\b|\badd\b|\bjod\b", "+"), (r"\bminus\b|\bsubtract\b|\bghata\b", "-"),
          (r"\b(times|multiplied by|multiply by|into|guna)\b|\bx\b", "*"),
          (r"\b(divided by|over|divide by|bhag)\b", "/"), (r"\b(mod|modulo)\b", "%"),
          (r"\b(to the power of|raised to the power of|raised to|to the power|power)\b", "**")]


def to_expression(query: str) -> str:
    q = query.lower().strip().rstrip("?.")
    q = re.sub(r"^(hey jarvis,?\s*)?(calculate|compute|evaluate|what is|what's|how much is|kitna hai|kitna hota hai)\s+", "", q)
    q = re.sub(r"\s+(kitna hai|kitna hota hai|equals|please)$", "", q)
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:percent|%)\s*of\s*(\d+(?:\.\d+)?)", q)
    if m:
        return f"({m.group(1)}/100)*{m.group(2)}"
    m = re.fullmatch(r"(?:the\s+)?(?:square\s*root\s*(?:of)?|sqrt)\s*(\d+(?:\.\d+)?)", q)
    if m:
        return f"sqrt({m.group(1)})"
    q = re.sub(r"(\d+(?:\.\d+)?)\s*squared", r"\1**2", q)
    q = re.sub(r"(\d+(?:\.\d+)?)\s*cubed", r"\1**3", q)
    for pat, rep in _WORDS:
        q = re.sub(pat, rep, q)
    q = q.replace("×", "*").replace("÷", "/").replace("^", "**")
    if re.search(r"[a-z]", q):
        return ""
    return re.sub(r"\s+", "", q)


def _looks_like_math(expr: str) -> bool:
    return bool(re.fullmatch(r"[\d.+\-*/%()sqrt]+", expr)) and bool(re.search(r"\d\s*(\*\*|[-+*/%])\s*[\d(]|sqrt\(", expr))


class CalculatorSkill(BaseSkill):
    name = "Calculator"
    keywords = ["calculate", "plus", "minus", "times", "divided", "percent", "square root", "kitna"]

    def can_handle(self, query: str) -> bool:
        return _looks_like_math(to_expression(query))

    def confidence(self, query: str) -> float:
        """Short arithmetic is certain; math buried in a long sentence probably needs reasoning."""
        if not self.can_handle(query):
            return 0.0
        return 0.95 if len(query.split()) <= 10 else 0.5

    def execute(self, query: str) -> str:
        expr = to_expression(query)
        try:
            value = safe_eval(expr)
        except ZeroDivisionError:
            return "You can't divide by zero."
        except Exception:
            return "I couldn't work that out."
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        elif isinstance(value, float):
            value = round(value, 4)
        return f"That's {value:,}." if isinstance(value, int) else f"That's {value}."
