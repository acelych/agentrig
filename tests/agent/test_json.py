import os
import stat
from collections import UserDict
from enum import Enum
from types import MappingProxyType

import pytest

from agentrig import Json

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("value", [None, False, pytest.param(1 << 20000, id="large-int"), -0.0, "\u2603"])
def test_memory_operations_keep_scalars(value):
    assert Json.validate(value) is None
    assert Json.copy(value) is value


@pytest.mark.parametrize("value", [
    [float("nan")], {"n": float("inf")}, {"n": float("-inf")},
    {"items": [{1: "no"}]}, {"items": (1, 2)}, {"items": {1, 2}},
    {"items": b"text"}, {"items": object()},
])
def test_memory_operations_reject_non_json_values(value):
    for operation in (Json.validate, Json.copy):
        with pytest.raises(ValueError):
            operation(value)


def test_memory_operations_accept_string_enum_keys():
    class Field(str, Enum):
        ITEMS = "items"

    value = MappingProxyType({Field.ITEMS: [1]})
    assert Json.validate(value) is None
    assert Json.copy(value) == {"items": [1]}


def test_memory_operations_reject_cycles_through_lists_and_mappings():
    array = []
    array.append(array)
    obj = {"inner": []}
    obj["inner"].append(MappingProxyType(obj))
    for operation in (Json.validate, Json.copy):
        for value in (array, obj):
            with pytest.raises(ValueError):
                operation(value)


def test_copy_normalizes_nested_mappings_and_accepts_shared_subtrees():
    child = UserDict({"items": [1]})
    source = MappingProxyType({"first": [child], "second": child})
    assert Json.validate(source) is None
    assert source["first"][0] is source["second"] is child
    result = Json.copy(source)
    assert result == {"first": [{"items": [1]}], "second": {"items": [1]}}
    assert type(result) is type(result["first"][0]) is type(result["second"]) is dict
    result["first"][0]["items"].append(2)
    assert child["items"] == result["second"]["items"] == [1]


@pytest.mark.parametrize(("text", "expected"), [
    ('null', None),
    ('false', False),
    ('42', 42),
    ('-1.25e2', -125.0),
    (r'"\u2603\n"', "\u2603\n"),
    ('[]', []),
    ('{}', {}),
    ('{"items": [true, null, {"n": 3}]}', {"items": [True, None, {"n": 3}]}),
])
def test_loads_returns_json_value(text, expected):
    result = Json.loads(text)
    assert type(result) is type(expected)
    assert result == expected


@pytest.mark.parametrize("text", [b"null", bytearray(b"{}"), None, 42])
def test_loads_rejects_non_text(text):
    with pytest.raises(TypeError):
        Json.loads(text)


def test_decode_returns_absolute_cursor_and_leaves_following_record():
    prefix = 'vendor/model\n  '
    record = '{"name": "\u2603", "limit": 12}'
    text = prefix + record + '\n[true]'
    value, end = Json.decode(text, len(prefix))
    assert value == {"name": "\u2603", "limit": 12}
    assert end == len(prefix + record)
    assert Json.decode(text, end + 1) == ([True], len(text))
    assert Json.decode('null trailing') == (None, 4)
    assert Json.loads(' \r\n null \t') is None


@pytest.mark.parametrize("record", ['{"a": {"x": 1, "x": 2}}', '[-1e999]', 'NaN', '[Infinity]', '[1,]'])
def test_decode_rejects_invalid_prefix_values(record):
    with pytest.raises(ValueError):
        Json.decode('meta\n' + record + '\nnull', 5)


def test_jsonc_preserves_strings_and_accepts_trailing_commas_and_comments():
    text = (
        '// start\r'
        r'{"//": ["https://example.test/a/*x*/", "quote: \" ,]", "slash: \\",],'
        '\n/* before closing an object */}\n// end'
    )
    assert Json.loads(text, jsonc=True) == {
        "//": ["https://example.test/a/*x*/", 'quote: " ,]', "slash: \\"]
    }


@pytest.mark.parametrize("text", ['/* comment */ null', 'true // comment', '[1,]', '{"a": 1,}'])
def test_jsonc_extensions_require_opt_in(text):
    with pytest.raises(ValueError):
        Json.loads(text)


@pytest.mark.parametrize("jsonc", [False, True])
@pytest.mark.parametrize("text", [
    '{"a": 1, "a": 2}', r'[{"a": 1, "\u0061": 2}]',
    'NaN', '[Infinity]', '{"n": -Infinity}', '1e999', '[-1e999]',
    'true false',
])
def test_both_modes_reject_ambiguous_or_non_finite_values(text, jsonc):
    with pytest.raises(ValueError):
        Json.loads(text, jsonc=jsonc)


@pytest.mark.parametrize("text", [
    'tr/**/ue', '1/* space */2', '-// space\n1', '1e/**/+2',
    '[/* empty */ ,]', '{/* empty */ ,}', '[1,/**/,]', '{"n": 1,,}',
    '{"n": ,}', '{"n",}', '[1,}', '[1 2,]', 'null /* unterminated',
    '{n: 1,}', "['single quotes',]", r'["invalid \q",]',
])
def test_jsonc_does_not_repair_invalid_syntax(text):
    with pytest.raises(ValueError):
        Json.loads(text, jsonc=True)


def test_json_file_roundtrip_and_permissions(tmp_path):
    target = tmp_path / "nested" / "value.json"
    value = {"items": [1, True, None], "text": "\u2603"}
    Json.writeFile(str(target), value)
    assert Json.readFile(target) == value
    assert value["text"].encode("utf-8") in target.read_bytes()
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_json_file_rejects_invalid_utf8_and_requires_jsonc_opt_in(tmp_path):
    target = tmp_path / "value.json"
    target.write_bytes(b'"\xff"')
    with pytest.raises(ValueError):
        Json.readFile(target)
    target.write_text('/* note */ [1,]', encoding="utf-8")
    with pytest.raises(ValueError):
        Json.readFile(target)
    assert Json.readFile(target, jsonc=True) == [1]


@pytest.mark.parametrize("stage", ["fsync", "replace"])
def test_json_file_failed_write_preserves_target_and_removes_temporary_file(tmp_path, monkeypatch, stage):
    target = tmp_path / "value.json"
    Json.writeFile(target, [1])

    def fail(*args):
        raise OSError(stage)

    with monkeypatch.context() as patch:
        patch.setattr(os, stage, fail)
        with pytest.raises(OSError):
            Json.writeFile(target, [2])
    assert Json.readFile(target) == [1]
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_json_file_rejects_non_finite_values_without_modifying_target(tmp_path, value):
    target = tmp_path / "value.json"
    Json.writeFile(target, [1])
    with pytest.raises(ValueError):
        Json.writeFile(target, [value])
    assert Json.readFile(target) == [1]
    assert list(tmp_path.iterdir()) == [target]
