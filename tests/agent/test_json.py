import pytest

from agentrig.utils.misc import Json

pytestmark = pytest.mark.unit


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
