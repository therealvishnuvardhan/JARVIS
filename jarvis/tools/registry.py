"""Tool registry.

Decorate a plain Python function with @tool and it becomes something Claude can call:
the JSON schema is generated from the type hints, the description from the docstring.

    @tool(tier=Tier.CONFIRM, confirm="Close {name}?")
    def close_app(name: str) -> str:
        '''Close a running application.

        Args:
            name: App name, e.g. "chrome".
        '''
"""

from __future__ import annotations

import inspect
import re
import types
import typing
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Literal, get_args, get_origin


class Tier(str, Enum):
    SAFE = "safe"          # runs immediately
    CONFIRM = "confirm"    # owner must say/type yes
    VERIFY = "verify"      # yes + PIN
    BLOCKED = "blocked"    # never runs


TierSpec = Tier | Callable[[dict[str, Any]], Tier]


@dataclass
class Tool:
    name: str
    func: Callable[..., Any]
    description: str
    input_schema: dict[str, Any]
    tier: TierSpec
    confirm: str | Callable[[dict[str, Any]], str] | None = None
    # Optional: args -> (approval key, what the user approves). One "yes" then covers every call with the
    # same key for the rest of the conversation, e.g. ("edit:E:/Projects/app", "Edit files in app").
    scope: Callable[[dict[str, Any]], tuple[str, str] | None] | None = None

    def tier_for(self, args: dict[str, Any]) -> Tier:
        return self.tier(args) if callable(self.tier) else self.tier

    def approval_scope(self, args: dict[str, Any]) -> tuple[str, str] | None:
        try:
            return self.scope(args) if self.scope else None
        except Exception:
            return None

    def describe(self, args: dict[str, Any]) -> str:
        """Human-readable sentence for the confirmation prompt."""
        if callable(self.confirm):
            try:
                return self.confirm(args)
            except Exception:
                pass
        elif self.confirm:
            try:
                return self.confirm.format(**args)
            except (KeyError, IndexError, ValueError):
                pass
        shown = ", ".join(f"{k}={v!r}" for k, v in args.items())
        return f"{self.name}({shown})"

    def api_definition(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "input_schema": self.input_schema}


_TOOLS: dict[str, Tool] = {}


def all_tools() -> list[Tool]:
    return list(_TOOLS.values())


def get_tool(name: str) -> Tool | None:
    return _TOOLS.get(name)


def tool(tier: TierSpec = Tier.SAFE, confirm: str | None = None,
         scope: Callable[[dict[str, Any]], tuple[str, str] | None] | None = None,
         ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
        description, schema = _schema_from_function(fn)
        _TOOLS[fn.__name__] = Tool(fn.__name__, fn, description, schema, tier, confirm, scope)
        return fn

    return deco


# ---------------------------------------------------------------- schema generation

_PY_TO_JSON = {str: "string", int: "integer", float: "number", bool: "boolean"}


def _json_type(hint: Any) -> dict[str, Any]:
    origin = get_origin(hint)
    if origin in (typing.Union, types.UnionType):  # Optional[X] / X | None -> X
        inner = [a for a in get_args(hint) if a is not type(None)]
        if len(inner) == 1:
            return _json_type(inner[0])
        raise TypeError(f"Unsupported union type: {hint!r}")
    if origin is Literal:
        values = list(get_args(hint))
        return {"type": _PY_TO_JSON[type(values[0])], "enum": values}
    if origin in (list, typing.List):
        (item,) = get_args(hint) or (str,)
        return {"type": "array", "items": _json_type(item)}
    if hint in _PY_TO_JSON:
        return {"type": _PY_TO_JSON[hint]}
    raise TypeError(f"Unsupported tool parameter type: {hint!r}")


def _parse_docstring(doc: str) -> tuple[str, dict[str, str]]:
    doc = inspect.cleandoc(doc or "")
    summary, _, args_block = doc.partition("Args:")
    arg_docs: dict[str, str] = {}
    current = None
    for line in args_block.splitlines():
        m = re.match(r"\s*(\w+)\s*:\s*(.*)", line)
        if m and not line.startswith(" " * 8):
            current = m.group(1)
            arg_docs[current] = m.group(2).strip()
        elif current and line.strip():
            arg_docs[current] += " " + line.strip()
    return " ".join(summary.split()), arg_docs


def _schema_from_function(fn: Callable[..., Any]) -> tuple[str, dict[str, Any]]:
    description, arg_docs = _parse_docstring(fn.__doc__ or "")
    hints = typing.get_type_hints(fn)
    properties: dict[str, Any] = {}
    required: list[str] = []
    for pname, param in inspect.signature(fn).parameters.items():
        prop = _json_type(hints[pname])
        if pname in arg_docs:
            prop["description"] = arg_docs[pname]
        if param.default is inspect.Parameter.empty:
            required.append(pname)
        elif param.default is not None:
            prop["default"] = param.default
        properties[pname] = prop
    schema = {"type": "object", "properties": properties, "required": required, "additionalProperties": False}
    return description, schema


# ---------------------------------------------------------------- input validation

def validate_args(t: Tool, args: Any) -> str | None:
    """Return an error message if args don't match the tool's schema, else None."""
    if not isinstance(args, dict):
        return "Tool input must be a JSON object."
    props = t.input_schema["properties"]
    for key in t.input_schema["required"]:
        if key not in args:
            return f"Missing required argument '{key}'."
    for key, value in args.items():
        if key not in props:
            return f"Unknown argument '{key}'."
        err = _check_value(key, value, props[key])
        if err:
            return err
    return None


def _check_value(key: str, value: Any, spec: dict[str, Any]) -> str | None:
    kind = spec["type"]
    ok = {
        "string": isinstance(value, str),
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "number": isinstance(value, (int, float)) and not isinstance(value, bool),
        "boolean": isinstance(value, bool),
        "array": isinstance(value, list),
    }[kind]
    if not ok:
        return f"Argument '{key}' must be of type {kind}."
    if "enum" in spec and value not in spec["enum"]:
        return f"Argument '{key}' must be one of {spec['enum']}."
    if kind == "array":
        for item in value:
            err = _check_value(key, item, spec["items"])
            if err:
                return err
    return None
