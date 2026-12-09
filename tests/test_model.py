"""
Tests for heurix.core.model, the small pydantic-compatible base behind ProjectContext and the policy models.

The expected messages and conversions are pydantic v2's lax-mode behaviour, which `.heurix.toml`
warnings and `hx scan` output were built on.
"""

from __future__ import annotations

import copy
from typing import Annotated, Any, Literal

import pytest

from heurix.core.model import (
    AfterValidator,
    BeforeValidator,
    Field,
    Model,
    ValidationError,
    field_validator,
    model_validator,
)


def _reject_bool(value: Any) -> Any:
    if isinstance(value, bool):
        raise ValueError("Boolean is not a valid integer")
    return value


def _strip_non_empty(value: str) -> str:
    if not value.strip():
        raise ValueError("String value must not be empty")
    return value.strip()


class Inner(Model):
    name: Annotated[str, AfterValidator(_strip_non_empty)]
    port: Annotated[int, BeforeValidator(_reject_bool), Field(ge=1, le=65535)] | None = None


class Outer(Model):
    flag: bool = False
    count: int = Field(default=60, ge=1, le=360)
    ratio: float = 1.0
    label: str | None = None
    kind: Literal["a", "b"] = "a"
    tags: list[str] = Field(default_factory=list)
    nested: list[list[str]] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    if_: str | None = Field(default=None, alias="if")
    inner: Inner | None = None
    inners: dict[str, Inner] = Field(default_factory=dict)
    anything: Any = None

    @field_validator("env", mode="before")
    @classmethod
    def _stringify(cls, val: Any) -> Any:
        return {k: str(v) for k, v in val.items()} if isinstance(val, dict) else val

    @field_validator("tags")
    @classmethod
    def _dedupe(cls, val: list[str]) -> list[str]:
        return list(dict.fromkeys(val))


def _errors(exc: pytest.ExceptionInfo[ValidationError]) -> list[tuple[tuple[Any, ...], str]]:
    return [(tuple(e["loc"]), e["msg"]) for e in exc.value.errors()]


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    [
        ("count", "10", 10),
        ("count", " 7 ", 7),
        ("count", "1.0", 1),
        ("count", "1_0", 10),
        ("count", 2.0, 2),
        ("count", True, 1),
        ("flag", "yes", True),
        ("flag", "OFF", False),
        ("flag", 1, True),
        ("flag", 0.0, False),
        ("ratio", 1, 1.0),
        ("ratio", "1e3", 1000.0),
        ("tags", ("x", "y", "x"), ["x", "y"]),
        ("tags", {"z"}, ["z"]),
        ("kind", "b", "b"),
        ("anything", {"k": [1]}, {"k": [1]}),
    ],
)
def test_lax_conversions_match_pydantic(field: str, value: Any, expected: Any) -> None:
    result = getattr(Outer(**{field: value}), field)
    assert result == expected
    assert type(result) is type(expected)


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"count": "1.5"}, [(("count",), "Input should be a valid integer, unable to parse string as an integer")]),
        ({"count": 1.5}, [(("count",), "Input should be a valid integer, got a number with a fractional part")]),
        ({"count": float("nan")}, [(("count",), "Input should be a finite number")]),
        ({"count": 0}, [(("count",), "Input should be greater than or equal to 1")]),
        ({"count": 361}, [(("count",), "Input should be less than or equal to 360")]),
        ({"count": None}, [(("count",), "Input should be a valid integer")]),
        ({"flag": 2}, [(("flag",), "Input should be a valid boolean, unable to interpret input")]),
        ({"flag": " true "}, [(("flag",), "Input should be a valid boolean, unable to interpret input")]),
        ({"flag": 1.5}, [(("flag",), "Input should be a valid boolean")]),
        ({"ratio": "x"}, [(("ratio",), "Input should be a valid number, unable to parse string as a number")]),
        ({"label": 5}, [(("label",), "Input should be a valid string")]),
        ({"kind": "A"}, [(("kind",), "Input should be 'a' or 'b'")]),
        ({"tags": "abc"}, [(("tags",), "Input should be a valid list")]),
        (
            {"tags": ["a", 1, None]},
            [(("tags", 1), "Input should be a valid string"), (("tags", 2), "Input should be a valid string")],
        ),
        ({"env": [1]}, [(("env",), "Input should be a valid dictionary")]),
        ({"inner": 3}, [(("inner",), "Input should be a valid dictionary or instance of Inner")]),
        ({"inner": {}}, [(("inner", "name"), "Field required")]),
        ({"inner": {"name": " "}}, [(("inner", "name"), "Value error, String value must not be empty")]),
        ({"inner": {"name": "x", "port": True}}, [(("inner", "port"), "Value error, Boolean is not a valid integer")]),
        ({"inner": {"name": "x", "port": 0}}, [(("inner", "port"), "Input should be greater than or equal to 1")]),
        (
            {"inners": {"web": {"name": "x", "port": "70000"}}},
            [(("inners", "web", "port"), "Input should be less than or equal to 65535")],
        ),
        ({"if": 1}, [(("if",), "Input should be a valid string")]),
        ({"if_": 1}, [(("if_",), "Input should be a valid string")]),
    ],
)
def test_errors_report_pydantic_locations_and_messages(data: dict[str, Any], expected: list[Any]) -> None:
    with pytest.raises(ValidationError) as exc:
        Outer.model_validate(data)
    assert _errors(exc) == expected
    assert exc.value.error_count() == len(expected)
    assert isinstance(exc.value, ValueError)
    with pytest.raises(ValidationError):
        Outer(**data)


def test_validation_error_str_lists_each_problem() -> None:
    with pytest.raises(ValidationError) as exc:
        Outer(count=0, flag=2)
    text = str(exc.value)
    assert text.startswith("2 validation errors for Outer")
    assert "count\n  Input should be greater than or equal to 1" in text


def test_non_string_dict_key_reports_key_location() -> None:
    with pytest.raises(ValidationError) as exc:
        Outer(env={1: "x"}, inners={})
    # the before-validator stringifies values only; keys stay ints
    assert _errors(exc) == [(("env", 1, "[key]"), "Input should be a valid string")]


def test_aliases_populate_by_name_and_dump_by_alias() -> None:
    by_alias = Outer.model_validate({"if": "always()"})
    by_name = Outer(if_="always()")
    assert by_alias == by_name
    assert by_alias.model_fields_set == {"if_"}
    dumped = by_alias.model_dump(by_alias=True, exclude_none=True)
    assert dumped["if"] == "always()"
    assert "if_" not in dumped
    assert "label" not in dumped


def test_fields_set_tracks_input_and_assignment() -> None:
    obj = Outer(count=60)
    assert obj.model_fields_set == {"count"}  # explicitly passed, even when equal to the default
    obj.label = "x"
    assert obj.model_fields_set == {"count", "label"}
    obj.not_a_field = 1  # type: ignore[attr-defined]
    assert "not_a_field" not in obj.model_fields_set


def test_construction_copies_containers_but_keeps_model_instances() -> None:
    tags = ["a"]
    nested = [["x"]]
    inner = Inner(name="svc")
    obj = Outer(tags=tags, nested=nested, inner=inner, inners={"k": inner})
    assert obj.tags == tags and obj.tags is not tags
    assert obj.nested[0] is not nested[0]
    assert obj.inner is inner
    assert obj.inners["k"] is inner


def test_model_copy_shallow_deep_and_update() -> None:
    obj = Outer(tags=["a"], inner=Inner(name="svc"))
    shallow = obj.model_copy()
    assert shallow == obj and shallow is not obj
    assert shallow.tags is obj.tags
    deep = obj.model_copy(deep=True)
    assert deep.tags is not obj.tags and deep.inner is not obj.inner
    updated = obj.model_copy(update={"label": "new"})
    assert updated.label == "new" and obj.label is None
    assert updated.model_fields_set == {"tags", "inner", "label"}
    assert obj.model_fields_set == {"tags", "inner"}
    assert copy.deepcopy(obj) == obj


def test_model_dump_exclude_defaults_and_json_roundtrip() -> None:
    obj = Outer(count=60, label="é", inners={"a": {"name": "x", "port": 80}})
    assert obj.model_dump(exclude_defaults=True) == {"label": "é", "inners": {"a": {"name": "x", "port": 80}}}
    text = obj.model_dump_json(indent=2)
    assert '"label": "é"' in text
    assert obj.model_dump_json().startswith('{"flag":false,"count":60,')
    assert Outer.model_validate_json(text) == obj


def test_model_validate_returns_instances_unchanged() -> None:
    obj = Outer()
    assert Outer.model_validate(obj) is obj


class _WithModelValidators(Model):
    low: int = 1
    high: int = 2

    @model_validator(mode="before")
    @classmethod
    def _swap_alias(cls, data: Any) -> Any:
        if isinstance(data, dict) and "max" in data:
            data = {**data, "high": data["max"]}
        return data

    @model_validator(mode="after")
    def _ordered(self) -> _WithModelValidators:
        if self.high < self.low:
            raise ValueError(f"high ({self.high}) must be >= low ({self.low})")
        return self


class _Child(_WithModelValidators):
    extra: str = ""


def test_model_validators_run_on_construction_and_are_inherited() -> None:
    assert _WithModelValidators(max=5).high == 5
    with pytest.raises(ValidationError) as exc:
        _WithModelValidators(low=3, high=1)
    assert _errors(exc) == [((), "Value error, high (1) must be >= low (3)")]
    with pytest.raises(ValidationError):
        _Child.model_validate({"low": 3, "max": 1})
    assert _Child(max=7, extra="x").high == 7


def test_unknown_keys_are_ignored_and_required_fields_enforced() -> None:
    assert Inner.model_validate({"name": "x", "unexpected": 1}).name == "x"
    with pytest.raises(ValidationError) as exc:
        Inner()  # type: ignore[call-arg]
    assert _errors(exc) == [(("name",), "Field required")]
