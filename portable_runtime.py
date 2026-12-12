"""Compile a bounded, declarative browser application."""
import ast
import hashlib
import html
import json
import keyword
import math
from pathlib import Path
import re


RUNTIME_GUIDE = """Return fields with id, label, type, value (a string), options (string array, empty except select).
Types: number, text, textarea, select, output. IDs are lowercase identifiers. Actions have label and code.
Action code is restricted Python. Read inputs as variables (number is a float, all other fields are strings).
Assign results to the existing field variables. Use plain assignments, +=, if/elif/else, for, break and continue.
Expressions: strings, numbers, booleans, lists, dictionaries, one-level list comprehensions, indexing/slicing,
f-strings (incl. :.2f), ternary, arithmetic, comparisons, and/or/not,
range/len/sum/min/max/round/abs/int/float/str/sorted/list/dict/set/enumerate/bool/reversed/all/any/zip.
Use sorted(values, key=lambda item: item[1], reverse=True) to order multi-part items.
Methods: split, splitlines, strip, lower, upper, replace, count, join, startswith, endswith, isdigit,
isalpha, find, append, extend, get, keys, values, items, add, discard.
No imports, functions, while, exceptions, network, files, custom HTML/JS, or third-party modules.
To preserve application state in a browser, encode it as text in fields and update those fields."""

TEMPLATE = Path(__file__).with_name("portable_app.html")
IDENTIFIER = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{0,47}")
FIELD = re.compile(r"[a-z][a-z0-9_]{0,47}")
FUNCTIONS = {
    "abs": (1, 1), "all": (1, 1), "any": (1, 1), "bool": (0, 1), "dict": (0, 1),
    "enumerate": (1, 2), "float": (0, 1), "int": (0, 1), "len": (1, 1), "list": (0, 1),
    "max": (1, None), "min": (1, None), "range": (1, 3), "reversed": (1, 1), "round": (1, 2),
    "set": (0, 1), "sorted": (1, 1), "str": (0, 1), "sum": (1, 2), "zip": (0, None),
}
METHODS = {
    "add": (1, 1), "append": (1, 1), "count": (1, 1), "discard": (1, 1),
    "endswith": (1, 1), "extend": (1, 1), "find": (1, 2), "get": (1, 2),
    "isalpha": (0, 0), "isdigit": (0, 0), "items": (0, 0), "join": (1, 1),
    "keys": (0, 0), "lower": (0, 0), "replace": (2, 3), "split": (0, 2),
    "splitlines": (0, 0), "startswith": (1, 1), "strip": (0, 1), "upper": (0, 0),
    "values": (0, 0),
}
TYPES = {"number", "text", "textarea", "select", "output"}
OPS = {
    ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/", ast.FloorDiv: "//", ast.Mod: "%",
    ast.Pow: "**", ast.USub: "-", ast.UAdd: "+", ast.Not: "not", ast.And: "and", ast.Or: "or",
    ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=",
    ast.In: "in", ast.NotIn: "not in", ast.Is: "==", ast.IsNot: "!=",
}
STRING_MAX = 16384
NODE_MAX = 450


def _text(value, *, maximum, name, required=False):
    if type(value) is not str or len(value) > maximum or (required and not value.strip()):
        raise ValueError(f"{name}: expected {'non-empty ' if required else ''}text of at most {maximum} characters")
    try:
        value.encode("utf-8")
    except UnicodeError as exc:
        raise ValueError(f"{name}: invalid Unicode") from exc
    if "\x00" in value:
        raise ValueError(f"{name}: null characters are not allowed")
    return value


def _operation(node):
    op = OPS.get(type(node))
    if op is None:
        raise ValueError(f"Unsupported operator: {type(node).__name__}")
    return op


def _target(node):
    if isinstance(node, ast.Name) and IDENTIFIER.fullmatch(node.id):
        return ["name", node.id]
    if isinstance(node, ast.Subscript) and not isinstance(node.slice, ast.Slice):
        return ["index", _expression(node.value), _expression(node.slice)]
    if isinstance(node, (ast.List, ast.Tuple)):
        return ["unpack", [_target(item) for item in node.elts]]
    raise ValueError(f"Line {node.lineno}: assignment requires a variable, element, or tuple of variables")


def _check_arity(node, name, args, signature):
    minimum, maximum = signature
    if len(args) < minimum or maximum is not None and len(args) > maximum:
        choices = f"{minimum} or more" if maximum is None else str(minimum) if minimum == maximum else f"{minimum}–{maximum}"
        raise ValueError(f"Line {node.lineno}: {name}() expects {choices} arguments, received {len(args)}")


def _sorted_call(node, arguments):
    _check_arity(node, "sorted", arguments, FUNCTIONS["sorted"])
    options = {item.arg: item.value for item in node.keywords}
    if set(options) - {"key", "reverse"} or len(options) != len(node.keywords):
        raise ValueError(f"Line {node.lineno}: sorted() accepts key and reverse keyword arguments")
    reverse = _expression(options["reverse"]) if "reverse" in options else ["value", False]
    if "key" not in options:
        return ["sort", arguments[0], reverse, None]
    key = options["key"]
    if isinstance(key, ast.Constant) and key.value is None:
        return ["sort", arguments[0], reverse, None]
    if isinstance(key, ast.Name) and key.id in {"str", "float", "int", "abs", "len"}:
        return ["sort", arguments[0], reverse, ["item", ["call", key.id, [["name", "item"]]]]]
    if isinstance(key, ast.Lambda):
        params = key.args
        if len(params.args) == 1 and not any((params.posonlyargs, params.kwonlyargs, params.defaults,
                                            params.vararg, params.kwarg)):
            name = params.args[0].arg
            if IDENTIFIER.fullmatch(name):
                return ["sort", arguments[0], reverse, [name, _expression(key.body)]]
    raise ValueError(f"Line {node.lineno}: sorted key must be a simple one-argument lambda, str, float, int, abs, or len")


def _compile_call(node):
    target = node.func
    if isinstance(target, ast.Name) and target.id in FUNCTIONS:
        name = target.id
        arguments = [_expression(arg) for arg in node.args]
        if name == "sorted":
            return _sorted_call(node, arguments)
        if node.keywords:
            keyword_arg = {"round": "ndigits", "enumerate": "start", "sum": "start"}.get(name)
            if keyword_arg is None or len(arguments) != 1 or len(node.keywords) != 1 or node.keywords[0].arg != keyword_arg:
                guidance = f"; it supports the {keyword_arg} keyword" if keyword_arg else "; use positional arguments"
                raise ValueError(f"Line {node.lineno}: unsupported keyword for {name}(){guidance}")
            arguments.append(_expression(node.keywords[0].value))
        _check_arity(node, name, arguments, FUNCTIONS[name])
        return ["call", name, arguments]
    if isinstance(target, ast.Attribute) and target.attr in METHODS:
        name = target.attr
        if node.keywords:
            raise ValueError(f"Line {node.lineno}: .{name}() uses positional arguments")
        arguments = [_expression(arg) for arg in node.args]
        _check_arity(node, f".{name}", arguments, METHODS[name])
        return ["method", name, _expression(target.value), arguments]
    if isinstance(target, ast.Name):
        supported = ", ".join(FUNCTIONS)
        raise ValueError(f"Line {node.lineno}: unsupported function {target.id}(). Use a loop or a supported function: {supported}")
    if isinstance(target, ast.Attribute):
        supported = ", ".join(METHODS)
        raise ValueError(f"Line {node.lineno}: unsupported method .{target.attr}(). Use a loop or a supported method: {supported}")
    raise ValueError(f"Line {node.lineno}: call a supported function by name instead of {type(target).__name__}")


def _expression(node):
    if isinstance(node, ast.Constant):
        value = node.value
        if value is None or type(value) is bool:
            return ["value", value]
        if type(value) is str:
            return ["value", _text(value, maximum=STRING_MAX, name="String literal")]
        if type(value) in (int, float) and abs(value) <= 1_000_000_000_000:
            return ["value", value]
        raise ValueError("Unsupported literal")
    if isinstance(node, ast.Name) and IDENTIFIER.fullmatch(node.id):
        return ["name", node.id]
    if isinstance(node, (ast.Tuple, ast.List)):
        return ["list", [_expression(item) for item in node.elts]]
    if isinstance(node, ast.Set):
        return ["set_items", [_expression(item) for item in node.elts]]
    if isinstance(node, ast.Dict) and all(key is not None for key in node.keys):
        return ["dict", [[_expression(k), _expression(v)] for k, v in zip(node.keys, node.values)]]
    if isinstance(node, ast.BinOp):
        return ["bin", _operation(node.op), _expression(node.left), _expression(node.right)]
    if isinstance(node, ast.UnaryOp):
        return ["unary", _operation(node.op), _expression(node.operand)]
    if isinstance(node, ast.BoolOp):
        return ["bool", _operation(node.op), [_expression(value) for value in node.values]]
    if isinstance(node, ast.Compare):
        return ["compare", _expression(node.left),
                [[_operation(op), _expression(right)] for op, right in zip(node.ops, node.comparators)]]
    if isinstance(node, ast.IfExp):
        return ["choice", _expression(node.test), _expression(node.body), _expression(node.orelse)]
    if isinstance(node, ast.Subscript):
        if isinstance(node.slice, ast.Slice):
            return ["slice", _expression(node.value),
                    *[_expression(part) if part is not None else ["value", None]
                      for part in (node.slice.lower, node.slice.upper, node.slice.step)]]
        return ["index", _expression(node.value), _expression(node.slice)]
    if isinstance(node, ast.Call):
        return _compile_call(node)
    if isinstance(node, ast.JoinedStr):
        parts = []
        for value in node.values:
            if isinstance(value, ast.Constant):
                parts.append(_expression(value))
                continue
            syntax = value.format_spec.values if isinstance(value.format_spec, ast.JoinedStr) else []
            if any(not isinstance(part, ast.Constant) for part in syntax) or value.conversion not in (-1, 115):
                raise ValueError("Unsupported f-string conversion")
            pattern = "".join(part.value for part in syntax)
            if pattern and not re.fullmatch(r"(?:0?[1-9][0-9]?)?d|,d|,?(?:\.[0-8])?[f%]|,", pattern):
                raise ValueError("Use an f-string format such as :.2f, :,d, :02d or :,.2f")
            parts.append(["format", _expression(value.value), pattern])
        return ["join", parts]
    if isinstance(node, (ast.ListComp, ast.GeneratorExp)) and len(node.generators) == 1:
        rule = node.generators[0]
        if not rule.is_async:
            return ["comprehension", _target(rule.target), _expression(rule.iter), _expression(node.elt),
                    [_expression(condition) for condition in rule.ifs]]
    raise ValueError(f"Line {node.lineno}: unsupported expression {type(node).__name__}. Use assignments, arithmetic, loops or supported calls")


def _block(block, *, loop=False):
    result = []
    for statement in block:
        if isinstance(statement, ast.Assign):
            result.append(["set", [_target(target) for target in statement.targets], _expression(statement.value)])
        elif isinstance(statement, ast.AugAssign):
            target = _target(statement.target)
            result.append(["set", [target], ["bin", _operation(statement.op), target, _expression(statement.value)]])
        elif isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
            result.append(["do", _expression(statement.value)])
        elif isinstance(statement, ast.If):
            result.append(["if", _expression(statement.test), _block(statement.body, loop=loop),
                           _block(statement.orelse, loop=loop)])
        elif isinstance(statement, ast.For) and not statement.orelse:
            result.append(["for", _target(statement.target), _expression(statement.iter),
                           _block(statement.body, loop=True)])
        elif loop and isinstance(statement, (ast.Break, ast.Continue)):
            result.append([type(statement).__name__.lower()])
        elif not isinstance(statement, ast.Pass):
            raise ValueError(f"Line {statement.lineno}: unsupported statement {type(statement).__name__}. Use assignments, if, or for")
    return result


def compile_spec(spec):
    if not isinstance(spec, dict):
        raise ValueError("Expected an application object")
    title = _text(spec.get("title"), required=True, maximum=100, name="Title").strip()
    description = _text(spec.get("description", ""), maximum=700, name="Description")
    raw_fields = spec.get("fields")
    raw_actions = spec.get("actions")
    if not isinstance(raw_fields, list) or not 1 <= len(raw_fields) <= 16:
        raise ValueError("An application needs 1 to 16 fields")
    if not isinstance(raw_actions, list) or not 1 <= len(raw_actions) <= 8:
        raise ValueError("An application needs 1 to 8 actions")
    fields, identifiers = [], set()
    for field in raw_fields:
        if not isinstance(field, dict):
            raise ValueError("Expected a field object")
        identifier, kind = field.get("id"), field.get("type")
        if (not isinstance(identifier, str) or not FIELD.fullmatch(identifier) or identifier in identifiers
                or keyword.iskeyword(identifier)):
            raise ValueError("Field ids must be unique lowercase identifiers")
        if not isinstance(kind, str) or kind not in TYPES:
            raise ValueError(f"Unsupported field type: {kind}")
        identifiers.add(identifier)
        value = _text(field.get("value", "0" if kind == "number" else ""),
                      maximum=STRING_MAX, name=f"{identifier} value")
        options = field.get("options", [])
        if not isinstance(options, list) or len(options) > 30:
            raise ValueError(f"{identifier}: choices must be a list of at most 30 strings")
        options = [_text(item, required=True, maximum=100, name=f"{identifier} choice") for item in options]
        if kind == "select":
            if not options or len(set(options)) != len(options):
                raise ValueError(f"{identifier}: select fields need distinct choices")
            value = value or options[0]
            if value not in options:
                raise ValueError(f"{identifier}: select default must be a choice")
        if kind == "number":
            try:
                if not math.isfinite(float(value or 0)):
                    raise ValueError()
            except ValueError as exc:
                raise ValueError(f"{identifier}: invalid initial number") from exc
        fields.append({"id": identifier, "type": kind, "value": value, "options": options,
                       "label": _text(field.get("label"), required=True, maximum=100, name=f"{identifier} label")})
    actions = []
    for action in raw_actions:
        if not isinstance(action, dict):
            raise ValueError("Expected an action object")
        label = _text(action.get("label"), required=True, maximum=80, name="Action label")
        source = _text(action.get("code"), required=True, maximum=8000, name="Action code")
        try:
            root = ast.parse(source, mode="exec")
            if sum(1 for _ in ast.walk(root)) > NODE_MAX:
                raise ValueError("Action code is too complex")
            program = _block(root.body)
        except SyntaxError as exc:
            raise ValueError(f"{label}, line {exc.lineno}: {exc.msg}") from exc
        except (ValueError, RecursionError) as exc:
            raise ValueError(f"{label}: {exc}") from exc
        if not program:
            raise ValueError("Action has no statements")
        actions.append({"label": label, "program": program})
    return {"title": title, "description": description, "fields": fields, "actions": actions}


def compile_artifact(spec):
    data = compile_spec(spec)
    payload = json.dumps(data, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    data["key"] = hashlib.sha256(payload.encode()).hexdigest()[:24]
    payload = json.dumps(data, ensure_ascii=True, separators=(",", ":"), allow_nan=False).replace("<", "\\u003c")
    replacements = {"TITLE": html.escape(data["title"]), "DATA": payload}
    return re.sub(r"%%(TITLE|DATA)%%", lambda match: replacements[match[1]], TEMPLATE.read_text(encoding="utf-8"))
