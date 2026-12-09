"""
Small typed-model base for Heurix's IR (`ProjectContext`) and `.heurix.toml` policy models.

It replaces pydantic with the subset Heurix uses, keeping pydantic's behaviour where users can
see it: lax conversion of TOML/JSON values (``"10"`` -> ``10``, ``"yes"`` -> ``True``),
error locations and messages (``Input should be a valid integer``), field aliases,
``model_fields_set``, and the ``model_*`` method names. Subclasses are dataclasses with
keyword-only construction, and construction validates exactly like ``model_validate``.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import math
import re
import types
import typing
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal, Union, get_args, get_origin

if TYPE_CHECKING:
    from typing_extensions import Self, dataclass_transform
else:

    def dataclass_transform(**_kwargs: Any) -> Callable[[Any], Any]:
        return lambda obj: obj


__all__ = [
    "AfterValidator",
    "BeforeValidator",
    "Field",
    "Model",
    "ValidationError",
    "field_validator",
    "model_validator",
]

_MISSING: Any = dataclasses.MISSING
_FIELDS_SET = "_model_fields_set"


# ---------------------------------------------------------------------------
# Public API: field specs, validators, errors
# ---------------------------------------------------------------------------


def Field(
    default: Any = _MISSING,
    *,
    default_factory: Callable[[], Any] | None = None,
    alias: str | None = None,
    ge: float | None = None,
    le: float | None = None,
) -> Any:
    """Declare a field's default, input alias and numeric bounds (also usable inside ``Annotated``)."""
    metadata = {"alias": alias, "ge": ge, "le": le}
    if default_factory is not None:
        return dataclasses.field(default_factory=default_factory, metadata=metadata)
    return dataclasses.field(default=default, metadata=metadata)


@dataclasses.dataclass(frozen=True)
class BeforeValidator:
    """``Annotated`` marker: run ``func(value)`` before type conversion."""

    func: Callable[[Any], Any]


@dataclasses.dataclass(frozen=True)
class AfterValidator:
    """``Annotated`` marker: run ``func(value)`` after type conversion."""

    func: Callable[[Any], Any]


class ValidationError(ValueError):
    """Raised when input does not fit a model; ``errors()`` lists ``{"loc", "msg"}`` entries."""

    def __init__(self, title: str, errors: list[dict[str, Any]]):
        self.title = title
        self._errors = errors
        super().__init__(self._render())

    def errors(self) -> list[dict[str, Any]]:
        return [dict(e) for e in self._errors]

    def error_count(self) -> int:
        return len(self._errors)

    def _render(self) -> str:
        count = len(self._errors)
        lines = [f"{count} validation error{'s' if count != 1 else ''} for {self.title}"]
        for err in self._errors:
            lines.append(".".join(str(part) for part in err["loc"]) or "(root)")
            lines.append(f"  {err['msg']}")
        return "\n".join(lines)


@dataclasses.dataclass
class _ValidatorSpec:
    kind: Literal["field", "model"]
    mode: str
    func: Any  # classmethod or plain function
    fields: tuple[str, ...] = ()


def field_validator(*fields: str, mode: Literal["before", "after"] = "after") -> Callable[[Any], Any]:
    """Run a classmethod on a field's raw (``before``) or converted (``after``) value."""

    def decorator(func: Any) -> Any:
        return _ValidatorSpec("field", mode, func, fields)

    return decorator


def model_validator(*, mode: Literal["before", "after"]) -> Callable[[Any], Any]:
    """``before``: classmethod ``(cls, data) -> data``; ``after``: method ``(self) -> self``."""

    def decorator(func: Any) -> Any:
        return _ValidatorSpec("model", mode, func)

    return decorator


# ---------------------------------------------------------------------------
# Conversion
# ---------------------------------------------------------------------------

Loc = tuple[Any, ...]
_INVALID: Any = object()
_INT_RE = re.compile(r"[+-]?\d+(?:_\d+)*(?:\.0*)?")
_TRUE = frozenset({"1", "on", "t", "true", "y", "yes"})
_FALSE = frozenset({"0", "off", "f", "false", "n", "no"})


class _Errors(list[dict[str, Any]]):
    def add(self, loc: Loc, msg: str) -> Any:
        self.append({"loc": loc, "msg": msg})
        return _INVALID


def _value_error(exc: Exception) -> str:
    return f"Value error, {exc}"


def _check_bounds(value: Any, bounds: dict[str, Any], loc: Loc, errors: _Errors) -> Any:
    ge, le = bounds.get("ge"), bounds.get("le")
    if ge is not None and value < ge:
        return errors.add(loc, f"Input should be greater than or equal to {ge}")
    if le is not None and value > le:
        return errors.add(loc, f"Input should be less than or equal to {le}")
    return value


def _to_int(value: Any, loc: Loc, errors: _Errors) -> Any:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return errors.add(loc, "Input should be a finite number")
        if not value.is_integer():
            return errors.add(loc, "Input should be a valid integer, got a number with a fractional part")
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if _INT_RE.fullmatch(text):
            return int(text.split(".", 1)[0])
        return errors.add(loc, "Input should be a valid integer, unable to parse string as an integer")
    return errors.add(loc, "Input should be a valid integer")


def _to_float(value: Any, loc: Loc, errors: _Errors) -> Any:
    if isinstance(value, (bool, int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return errors.add(loc, "Input should be a valid number, unable to parse string as a number")
    return errors.add(loc, "Input should be a valid number")


def _to_bool(value: Any, loc: Loc, errors: _Errors) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if value in (0, 1):
            return bool(value)
        if isinstance(value, float) and not value.is_integer():
            return errors.add(loc, "Input should be a valid boolean")
        return errors.add(loc, "Input should be a valid boolean, unable to interpret input")
    if isinstance(value, str):
        lowered = value.lower()
        if lowered in _TRUE:
            return True
        if lowered in _FALSE:
            return False
        return errors.add(loc, "Input should be a valid boolean, unable to interpret input")
    return errors.add(loc, "Input should be a valid boolean")


def _to_str(value: Any, loc: Loc, errors: _Errors) -> Any:
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        try:
            return bytes(value).decode()
        except UnicodeDecodeError:
            pass
    return errors.add(loc, "Input should be a valid string")


def _literal_message(choices: tuple[Any, ...]) -> str:
    shown = [repr(c) for c in choices]
    joined = shown[0] if len(shown) == 1 else f"{', '.join(shown[:-1])} or {shown[-1]}"
    return f"Input should be {joined}"


def _convert(value: Any, tp: Any, loc: Loc, errors: _Errors, bounds: dict[str, Any] | None = None) -> Any:
    """Convert ``value`` to ``tp`` the way pydantic's lax mode does, recording errors at ``loc``."""
    bounds = bounds or {}
    origin = get_origin(tp)

    if origin is Annotated:
        base, *meta = get_args(tp)
        inner_bounds = dict(bounds)
        for item in meta:
            if isinstance(item, dataclasses.Field):
                inner_bounds.update({k: v for k, v in item.metadata.items() if k in ("ge", "le") and v is not None})
        for item in reversed(meta):
            if isinstance(item, BeforeValidator):
                try:
                    value = item.func(value)
                except (ValueError, AssertionError) as exc:
                    return errors.add(loc, _value_error(exc))
        value = _convert(value, base, loc, errors, inner_bounds)
        if value is _INVALID:
            return _INVALID
        for item in meta:
            if isinstance(item, AfterValidator):
                try:
                    value = item.func(value)
                except (ValueError, AssertionError) as exc:
                    return errors.add(loc, _value_error(exc))
        return value

    if origin is Union or origin is types.UnionType:
        options = get_args(tp)
        if value is None and type(None) in options:
            return None
        non_none = [opt for opt in options if opt is not type(None)]
        if len(non_none) == 1:
            return _convert(value, non_none[0], loc, errors, bounds)
        for opt in non_none:
            trial = _Errors()
            candidate = _convert(value, opt, loc, trial, bounds)
            if candidate is not _INVALID:
                return candidate
        return errors.add(loc, "Input does not match any allowed type")

    if origin is Literal:
        choices = get_args(tp)
        for choice in choices:
            if value == choice and type(value) is type(choice):
                return choice
        return errors.add(loc, _literal_message(choices))

    if tp is Any or tp is object:
        return value

    if origin in (list, tuple, set, frozenset) or tp is list:
        if isinstance(value, (str, bytes, bytearray, Mapping)) or not hasattr(value, "__iter__"):
            return errors.add(loc, "Input should be a valid list")
        (item_tp,) = get_args(tp) or (Any,)
        items = list(value)
        out = [_convert(item, item_tp, (*loc, i), errors) for i, item in enumerate(items)]
        return _INVALID if any(item is _INVALID for item in out) else out

    if origin is dict or tp is dict:
        if not isinstance(value, Mapping):
            return errors.add(loc, "Input should be a valid dictionary")
        key_tp, val_tp = get_args(tp) or (Any, Any)
        result: dict[Any, Any] = {}
        ok = True
        for key, item in value.items():
            new_key = _convert(key, key_tp, (*loc, key, "[key]"), errors)
            new_val = _convert(item, val_tp, (*loc, key), errors)
            if new_key is _INVALID or new_val is _INVALID:
                ok = False
            else:
                result[new_key] = new_val
        return result if ok else _INVALID

    if isinstance(tp, type) and issubclass(tp, Model):
        if isinstance(value, tp):
            return value
        if isinstance(value, Mapping):
            return tp._validate_mapping(value, loc, errors)
        return errors.add(loc, f"Input should be a valid dictionary or instance of {tp.__name__}")

    if tp is bool:
        return _to_bool(value, loc, errors)
    if tp is int:
        converted = _to_int(value, loc, errors)
        return converted if converted is _INVALID else _check_bounds(converted, bounds, loc, errors)
    if tp is float:
        converted = _to_float(value, loc, errors)
        return converted if converted is _INVALID else _check_bounds(converted, bounds, loc, errors)
    if tp is str:
        return _to_str(value, loc, errors)

    raise TypeError(f"Unsupported model field type: {tp!r}")


# ---------------------------------------------------------------------------
# Dumping
# ---------------------------------------------------------------------------


def _dump_value(value: Any, *, by_alias: bool, exclude_none: bool, exclude_defaults: bool) -> Any:
    if isinstance(value, Model):
        return value.model_dump(by_alias=by_alias, exclude_none=exclude_none, exclude_defaults=exclude_defaults)
    if isinstance(value, list):
        return [
            _dump_value(v, by_alias=by_alias, exclude_none=exclude_none, exclude_defaults=exclude_defaults)
            for v in value
        ]
    if isinstance(value, tuple):
        return tuple(
            _dump_value(v, by_alias=by_alias, exclude_none=exclude_none, exclude_defaults=exclude_defaults)
            for v in value
        )
    if isinstance(value, dict):
        return {
            k: _dump_value(v, by_alias=by_alias, exclude_none=exclude_none, exclude_defaults=exclude_defaults)
            for k, v in value.items()
        }
    return value


def _default_of(f: dataclasses.Field[Any]) -> Any:
    if f.default_factory is not _MISSING:
        return f.default_factory()  # type: ignore[operator]
    return f.default


# ---------------------------------------------------------------------------
# Model base
# ---------------------------------------------------------------------------


@dataclass_transform(kw_only_default=True, field_specifiers=(Field, dataclasses.field))
class Model:
    """Base for typed models: keyword construction validates and converts like pydantic's lax mode."""

    __heurix_validators__: ClassVar[list[_ValidatorSpec]] = []
    __heurix_hints__: ClassVar[dict[str, Any] | None] = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        specs: list[_ValidatorSpec] = []
        for base in reversed(cls.__mro__[1:]):
            specs.extend(s for s in getattr(base, "__heurix_validators__", []) if s not in specs)
        for name, attr in list(vars(cls).items()):
            if isinstance(attr, _ValidatorSpec):
                specs.append(attr)
                setattr(cls, name, attr.func)
        cls.__heurix_validators__ = specs
        cls.__heurix_hints__ = None
        dataclasses.dataclass(init=False, repr=True, eq=True)(cls)

    # -- construction -----------------------------------------------------

    def __init__(self, **data: Any) -> None:
        errors = _Errors()
        if not self._populate(data, (), errors):
            raise ValidationError(type(self).__name__, list(errors))

    def _populate(self, data: Any, loc: Loc, errors: _Errors) -> bool:
        """Run before-validators, convert fields, assign, run after-validators. False on any error."""
        cls = type(self)
        before = len(errors)
        try:
            for func in cls._specs("model", "before"):
                data = _call(func, cls, data)
        except (ValueError, AssertionError) as exc:
            errors.add(loc, _value_error(exc))
            return False
        if not isinstance(data, Mapping):
            errors.add(loc, f"Input should be a valid dictionary or instance of {cls.__name__}")
            return False
        values, fields_set = cls._convert_fields(data, loc, errors)
        if len(errors) > before:
            return False
        self._assign(values, fields_set)
        self._run_after_validators(loc, errors)
        return len(errors) == before

    def _assign(self, values: dict[str, Any], fields_set: set[str]) -> None:
        object.__setattr__(self, _FIELDS_SET, fields_set)
        for f in dataclasses.fields(self):  # type: ignore[arg-type]
            if f.name in values:
                object.__setattr__(self, f.name, values[f.name])
            else:
                object.__setattr__(self, f.name, _default_of(f))

    @classmethod
    def _hints(cls) -> dict[str, Any]:
        if cls.__heurix_hints__ is None:
            cls.__heurix_hints__ = typing.get_type_hints(cls, include_extras=True)
        return cls.__heurix_hints__

    @classmethod
    def _specs(cls, kind: str, mode: str, field: str | None = None) -> list[Any]:
        return [
            spec.func
            for spec in cls.__heurix_validators__
            if spec.kind == kind and spec.mode == mode and (field is None or field in spec.fields)
        ]

    @classmethod
    def _convert_fields(cls, data: Any, loc: Loc, errors: _Errors) -> tuple[dict[str, Any], set[str]]:
        hints = cls._hints()
        values: dict[str, Any] = {}
        fields_set: set[str] = set()
        for f in dataclasses.fields(cls):  # type: ignore[arg-type]
            alias = f.metadata.get("alias")
            key = alias if alias is not None and alias in data else f.name
            if key not in data:
                if f.default is _MISSING and f.default_factory is _MISSING:
                    errors.add((*loc, alias or f.name), "Field required")
                continue
            field_loc = (*loc, key)  # errors name the key the input used (alias or field name)
            raw = data[key]
            fields_set.add(f.name)
            bounds = {k: v for k, v in f.metadata.items() if k in ("ge", "le") and v is not None}
            try:
                for func in cls._specs("field", "before", f.name):
                    raw = _call(func, cls, raw)
            except (ValueError, AssertionError) as exc:
                errors.add(field_loc, _value_error(exc))
                continue
            value = _convert(raw, hints[f.name], field_loc, errors, bounds)
            if value is _INVALID:
                continue
            try:
                for func in cls._specs("field", "after", f.name):
                    value = _call(func, cls, value)
            except (ValueError, AssertionError) as exc:
                errors.add(field_loc, _value_error(exc))
                continue
            values[f.name] = value
        return values, fields_set

    def _run_after_validators(self, loc: Loc, errors: _Errors) -> None:
        for func in type(self)._specs("model", "after"):
            try:
                func(self)
            except (ValueError, AssertionError) as exc:
                errors.add(loc, _value_error(exc))
                return

    @classmethod
    def _validate_mapping(cls, data: Any, loc: Loc, errors: _Errors) -> Any:
        inst = cls.__new__(cls)
        return inst if inst._populate(data, loc, errors) else _INVALID

    def __setattr__(self, name: str, value: Any) -> None:
        object.__setattr__(self, name, value)
        if name in self.__dataclass_fields__:  # type: ignore[attr-defined]
            fields_set = self.__dict__.get(_FIELDS_SET)
            if fields_set is not None:
                fields_set.add(name)

    # -- pydantic-compatible API ------------------------------------------

    @property
    def model_fields_set(self) -> set[str]:
        return self.__dict__.setdefault(_FIELDS_SET, set())

    @classmethod
    def model_validate(cls, data: Any) -> Self:
        if isinstance(data, cls):
            return data
        errors = _Errors()
        result = cls._validate_mapping(data, (), errors)
        if errors or result is _INVALID:
            raise ValidationError(cls.__name__, list(errors))
        return result

    @classmethod
    def model_validate_json(cls, text: str | bytes) -> Self:
        return cls.model_validate(json.loads(text))

    def model_dump(
        self,
        *,
        by_alias: bool = False,
        exclude_none: bool = False,
        exclude_defaults: bool = False,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for f in dataclasses.fields(self):  # type: ignore[arg-type]
            value = getattr(self, f.name)
            if exclude_none and value is None:
                continue
            if exclude_defaults and (f.default is not _MISSING or f.default_factory is not _MISSING):
                if value == _default_of(f):
                    continue
            key = (f.metadata.get("alias") or f.name) if by_alias else f.name
            out[key] = _dump_value(
                value, by_alias=by_alias, exclude_none=exclude_none, exclude_defaults=exclude_defaults
            )
        return out

    def model_dump_json(self, *, indent: int | None = None) -> str:
        separators = (",", ":") if indent is None else (",", ": ")
        return json.dumps(self.model_dump(), indent=indent, separators=separators, ensure_ascii=False)

    def model_copy(self, *, update: Mapping[str, Any] | None = None, deep: bool = False) -> Self:
        copied = copy.deepcopy(self) if deep else copy.copy(self)
        object.__setattr__(copied, _FIELDS_SET, set(self.model_fields_set))
        for name, value in (update or {}).items():
            object.__setattr__(copied, name, value)
            if name in self.__dataclass_fields__:  # type: ignore[attr-defined]
                copied.model_fields_set.add(name)
        return copied


def _call(func: Any, cls: type, value: Any) -> Any:
    """Call a validator stored as classmethod/staticmethod/function with ``value``."""
    if isinstance(func, classmethod):
        return func.__func__(cls, value)
    if isinstance(func, staticmethod):
        return func.__func__(value)
    return func(cls, value)
