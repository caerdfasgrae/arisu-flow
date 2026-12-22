"""Zero-eval safe template interpolation and `when` condition evaluator."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

TEMPLATE_EXPR_RE = re.compile(r"\{\{(.*?)\}\}", re.DOTALL)
ALLOWED_ROOTS = frozenset({"steps", "vars", "env", "secrets", "run"})
FILTER_CALL_RE = re.compile(r"^([a-z_][a-z0-9_]*)(?:\((.*)\))?$")
PATH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class TemplateError(ValueError):
    """Raised when a template expression or `when` guard is invalid or unsafe."""


def _parse_literal(raw: str) -> Any:
    s = raw.strip()
    if not s:
        return ""
    if (s[0] == s[-1] == "'") or (s[0] == s[-1] == '"'):
        inner = s[1:-1]
        return (
            inner.replace("\\n", "\n")
            .replace("\\t", "\t")
            .replace("\\r", "\r")
            .replace('\\"', '"')
            .replace("\\'", "'")
        )
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "none"):
        return None
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if re.fullmatch(r"-?\d+\.\d+", s):
        return float(s)
    raise TemplateError(f"Unsupported literal in template expression: {raw!r}")


def _split_pipes(expr: str) -> list[str]:
    """Split an expression by `|` outside single/double quotes."""
    parts: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    escaped = False
    for ch in expr:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\" and quote is not None:
            buf.append(ch)
            escaped = True
            continue
        if ch in ("'", '"'):
            if quote is None:
                quote = ch
            elif quote == ch:
                quote = None
            buf.append(ch)
            continue
        if ch == "|" and quote is None:
            parts.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)
    if quote is not None:
        raise TemplateError(f"Unclosed string literal in expression: {expr!r}")
    parts.append("".join(buf).strip())
    return [p for p in parts if p]


def resolve_path(path_expr: str, context: Mapping[str, Any], *, strict: bool = False) -> Any:
    """Resolve a dot-delimited path safely (no dunder access, no eval)."""
    cleaned = path_expr.strip()
    if not cleaned:
        raise TemplateError("Empty path expression")
    if "__" in cleaned or "(" in cleaned or ")" in cleaned or "[" in cleaned or "]" in cleaned:
        raise TemplateError(f"Unsafe or unsupported expression syntax: {path_expr!r}")

    segments = cleaned.split(".")
    root = segments[0]
    if root not in ALLOWED_ROOTS:
        raise TemplateError(
            f"Root {root!r} is not allowed in template path {path_expr!r} "
            f"(allowed: {sorted(ALLOWED_ROOTS)})"
        )

    cur: Any = context.get(root)
    for seg in segments[1:]:
        if not PATH_SEGMENT_RE.match(seg):
            raise TemplateError(f"Invalid path segment {seg!r} in {path_expr!r}")
        if cur is None:
            if strict:
                raise TemplateError(f"Path not found: {path_expr!r}")
            return None
        if isinstance(cur, Mapping):
            if seg not in cur:
                if strict:
                    raise TemplateError(f"Key {seg!r} not found in {path_expr!r}")
                return None
            cur = cur[seg]
        elif isinstance(cur, list | tuple):
            if not seg.isdigit():
                if strict:
                    raise TemplateError(f"Expected list index, got {seg!r} in {path_expr!r}")
                return None
            idx = int(seg)
            if idx < 0 or idx >= len(cur):
                if strict:
                    raise TemplateError(f"Index {idx} out of range in {path_expr!r}")
                return None
            cur = cur[idx]
        else:
            if strict:
                raise TemplateError(f"Cannot traverse segment {seg!r} on {type(cur).__name__}")
            return None
    return cur


def _apply_filter(value: Any, filter_expr: str, context: Mapping[str, Any]) -> Any:
    m = FILTER_CALL_RE.match(filter_expr.strip())
    if not m:
        raise TemplateError(f"Invalid filter syntax: {filter_expr!r}")
    name = m.group(1)
    raw_arg = m.group(2)

    if name == "default":
        if raw_arg is None:
            fallback: Any = ""
        else:
            arg_s = raw_arg.strip()
            if arg_s.split(".", 1)[0] in ALLOWED_ROOTS:
                fallback = resolve_path(arg_s, context, strict=False)
            else:
                fallback = _parse_literal(arg_s)
        if value is None or value == "" or value == []:
            return fallback
        return value
    if name == "truncate":
        if raw_arg is None:
            raise TemplateError("truncate filter requires integer max length")
        limit = int(_parse_literal(raw_arg))
        s = "" if value is None else str(value)
        if len(s) <= limit:
            return s
        return s[: max(0, limit - 1)].rstrip() + "…"
    if name == "join":
        sep = str(_parse_literal(raw_arg)) if raw_arg is not None else "\n"
        if value is None:
            return ""
        if isinstance(value, list | tuple):
            return sep.join(str(x) for x in value)
        return str(value)
    if name == "upper":
        return "" if value is None else str(value).upper()
    if name == "lower":
        return "" if value is None else str(value).lower()
    if name == "strip":
        return "" if value is None else str(value).strip()
    if name == "len":
        return 0 if value is None else len(value)
    if name == "json":
        return json.dumps(value, ensure_ascii=False)
    raise TemplateError(f"Unknown template filter: {name!r}")


def eval_template_expr(expr: str, context: Mapping[str, Any]) -> Any:
    parts = _split_pipes(expr)
    if not parts:
        raise TemplateError("Empty template expression")
    head = parts[0]
    filters = parts[1:]

    # Allow missing path if followed by `default(...)`
    has_default = any(f.startswith("default") for f in filters)
    if (
        (head[0] in ("'", '"'))
        or head.lower() in ("true", "false", "null", "none")
        or re.fullmatch(r"-?\d+(?:\.\d+)?", head)
    ):
        val = _parse_literal(head)
    else:
        # Strict for `secrets.*` unless `default` filter is attached
        is_secret = head.startswith("secrets.")
        try:
            val = resolve_path(head, context, strict=(is_secret and not has_default))
        except KeyError as exc:
            if has_default:
                val = None
            else:
                raise TemplateError(str(exc)) from exc

    for filt in filters:
        val = _apply_filter(val, filt, context)
    return val


def render_value(obj: Any, context: Mapping[str, Any]) -> Any:
    """Recursively interpolate `{{ ... }}` expressions in strings, lists, and dicts."""
    if isinstance(obj, str):
        matches = list(TEMPLATE_EXPR_RE.finditer(obj))
        if not matches:
            return obj
        # Preserve native Python type when the entire string is a single expression
        if len(matches) == 1 and obj.strip() == matches[0].group(0):
            return eval_template_expr(matches[0].group(1), context)

        def _replace(match: re.Match[str]) -> str:
            res = eval_template_expr(match.group(1), context)
            if res is None:
                return ""
            if isinstance(res, dict | list):
                return json.dumps(res, ensure_ascii=False)
            return str(res)

        return TEMPLATE_EXPR_RE.sub(_replace, obj)
    if isinstance(obj, dict):
        return {k: render_value(v, context) for k, v in obj.items()}
    if isinstance(obj, list):
        return [render_value(v, context) for v in obj]
    return obj


# --- Safe `when` condition evaluator (token-based, zero eval) ---

_WHEN_TOKEN_RE = re.compile(
    r"""
    \s*(?:
        (?P<STRING>'(?:\\.|[^'])*'|"(?:\\.|[^"])*")
        |(?P<OP>==|!=|>=|<=|>|<)
        |(?P<LPAREN>\()
        |(?P<RPAREN>\))
        |(?P<NUMBER>-?\d+(?:\.\d+)?)
        |(?P<WORD>[A-Za-z_][A-Za-z0-9_.-]*)
    )
    """,
    re.VERBOSE,
)


def _tokenize_when(expr: str) -> list[tuple[str, str]]:
    cleaned = expr.strip()
    if cleaned.startswith("{{") and cleaned.endswith("}}"):
        cleaned = cleaned[2:-2].strip()
    tokens: list[tuple[str, str]] = []
    pos = 0
    while pos < len(cleaned):
        if cleaned[pos].isspace():
            pos += 1
            continue
        m = _WHEN_TOKEN_RE.match(cleaned, pos)
        if not m:
            raise TemplateError(f"Unexpected token in `when` expression at {cleaned[pos:]!r}")
        kind = m.lastgroup or "WORD"
        val = m.group(kind)
        tokens.append((kind, val))
        pos = m.end()
    return tokens


class _WhenParser:
    def __init__(self, tokens: list[tuple[str, str]], context: Mapping[str, Any]) -> None:
        self.tokens = tokens
        self.ctx = context
        self.pos = 0

    def peek(self) -> tuple[str, str] | None:
        if self.pos < len(self.tokens):
            return self.tokens[self.pos]
        return None

    def consume(self) -> tuple[str, str]:
        tok = self.tokens[self.pos]
        self.pos += 1
        return tok

    def parse_or(self) -> Any:
        left = self.parse_and()
        while (tok := self.peek()) and tok == ("WORD", "or"):
            self.consume()
            right = self.parse_and()
            left = bool(left) or bool(right)
        return left

    def parse_and(self) -> Any:
        left = self.parse_not()
        while (tok := self.peek()) and tok == ("WORD", "and"):
            self.consume()
            right = self.parse_not()
            left = bool(left) and bool(right)
        return left

    def parse_not(self) -> Any:
        if (tok := self.peek()) and tok == ("WORD", "not"):
            self.consume()
            return not bool(self.parse_not())
        return self.parse_comparison()

    def parse_comparison(self) -> Any:
        left = self.parse_atom()
        tok = self.peek()
        if not tok:
            return left
        if tok[0] == "OP":
            op = self.consume()[1]
            right = self.parse_atom()
            if op == "==":
                return left == right
            if op == "!=":
                return left != right
            if op == ">":
                return left is not None and right is not None and left > right
            if op == ">=":
                return left is not None and right is not None and left >= right
            if op == "<":
                return left is not None and right is not None and left < right
            if op == "<=":
                return left is not None and right is not None and left <= right
        if tok == ("WORD", "in"):
            self.consume()
            right = self.parse_atom()
            return right is not None and (left in right)
        if (
            tok == ("WORD", "not")
            and self.pos + 1 < len(self.tokens)
            and self.tokens[self.pos + 1] == ("WORD", "in")
        ):
            self.consume()
            self.consume()
            right = self.parse_atom()
            return right is None or (left not in right)
        return left

    def parse_atom(self) -> Any:
        tok = self.peek()
        if not tok:
            raise TemplateError("Unexpected end of `when` expression")
        kind, val = self.consume()
        if kind == "LPAREN":
            inner = self.parse_or()
            closing = self.peek()
            if not closing or closing[0] != "RPAREN":
                raise TemplateError("Unclosed parenthesis in `when` expression")
            self.consume()
            return inner
        if kind in ("STRING", "NUMBER"):
            return _parse_literal(val)
        if kind == "WORD":
            low = val.lower()
            if low in ("true", "false", "null", "none"):
                return _parse_literal(low)
            return resolve_path(val, self.ctx, strict=False)
        raise TemplateError(f"Unexpected token {val!r} in `when` expression")


def evaluate_when(expr: str | None, context: Mapping[str, Any]) -> bool:
    """Safely evaluate a step `when` guard expression without `eval()`."""
    if expr is None or not expr.strip():
        return True
    tokens = _tokenize_when(expr)
    if not tokens:
        return True
    parser = _WhenParser(tokens, context)
    result = parser.parse_or()
    if parser.peek() is not None:
        raise TemplateError(f"Unexpected trailing token in `when`: {parser.peek()}")
    return bool(result)
