from __future__ import annotations

import functools
import inspect
import operator
import sys
from typing import TYPE_CHECKING, Any, TypeVar

import pytest

from scrapy.exceptions import ScrapyDeprecationWarning
from scrapy.utils.defer import _aiter_errback
from scrapy.utils.python import (
    _as_async_generator,
    _collect_asyncgen,
    _looks_like_import_path,
    _MutableAsyncChain,
    binary_is_text,
    get_func_args,
    get_spec,
    memoizemethod_noargs,
    to_bytes,
    to_unicode,
    without_none_values,
)
from tests.utils.decorators import coroutine_test

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable, Mapping

_KT = TypeVar("_KT")
_VT = TypeVar("_VT")


class TestMutableAsyncChain:
    @staticmethod
    async def g1() -> AsyncIterator[int]:
        for i in range(3):
            yield i

    @staticmethod
    async def g2() -> AsyncIterator[int]:
        return
        yield

    @staticmethod
    async def g3() -> AsyncIterator[int]:
        for i in range(7, 10):
            yield i

    @staticmethod
    async def g4() -> AsyncIterator[int]:
        for i in range(3, 5):
            yield i
        1 / 0
        for i in range(5, 7):
            yield i

    @coroutine_test
    async def test_mutableasyncchain(self):
        m = _MutableAsyncChain(self.g1(), _as_async_generator(range(3, 7)))
        m.extend(self.g2())
        m.extend(self.g3())

        assert await anext(m) == 0
        results = await _collect_asyncgen(m)
        assert results == list(range(1, 10))

    @coroutine_test
    async def test_mutableasyncchain_exc(self):
        m = _MutableAsyncChain(self.g1())
        m.extend(self.g4())
        m.extend(self.g3())

        results = await _collect_asyncgen(_aiter_errback(m, lambda _: None))
        assert results == list(range(5))


class TestToUnicode:
    def test_converting_an_utf8_encoded_string_to_unicode(self):
        assert to_unicode(b"lel\xc3\xb1e") == "lel\xf1e"

    def test_converting_a_latin_1_encoded_string_to_unicode(self):
        assert to_unicode(b"lel\xf1e", "latin-1") == "lel\xf1e"

    def test_converting_a_unicode_to_unicode_should_return_the_same_object(self):
        assert to_unicode("\xf1e\xf1e\xf1e") == "\xf1e\xf1e\xf1e"

    def test_converting_a_strange_object_should_raise_type_error(self):
        with pytest.raises(TypeError):
            to_unicode(423)  # type: ignore[arg-type]

    def test_errors_argument(self):
        assert to_unicode(b"a\xedb", "utf-8", errors="replace") == "a\ufffdb"


class TestToBytes:
    def test_converting_a_unicode_object_to_an_utf_8_encoded_string(self):
        assert to_bytes("\xa3 49") == b"\xc2\xa3 49"

    def test_converting_a_unicode_object_to_a_latin_1_encoded_string(self):
        assert to_bytes("\xa3 49", "latin-1") == b"\xa3 49"

    def test_converting_a_regular_bytes_to_bytes_should_return_the_same_object(self):
        assert to_bytes(b"lel\xf1e") == b"lel\xf1e"

    def test_converting_a_strange_object_should_raise_type_error(self):
        with pytest.raises(TypeError):
            to_bytes(pytest)  # type: ignore[arg-type]

    def test_errors_argument(self):
        assert to_bytes("a\ufffdb", "latin-1", errors="replace") == b"a?b"


def test_memoizemethod_noargs():
    class A:
        @memoizemethod_noargs
        def cached(self) -> object:
            return object()

        def noncached(self) -> object:
            return object()

    a = A()
    one = a.cached()
    two = a.cached()
    three = a.noncached()
    assert one is two
    assert one is not three


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (b"hello", True),
        ("hello".encode("utf-16"), True),
        (b"<div>Price \xa3</div>", True),
        (b"\x02\xa3", False),
    ],
)
def test_binaryistext(value: bytes, expected: bool) -> None:
    with pytest.warns(ScrapyDeprecationWarning):
        assert binary_is_text(value) is expected


def test_binaryistext_not_bytes() -> None:
    with pytest.warns(ScrapyDeprecationWarning), pytest.raises(TypeError):
        binary_is_text("not bytes")  # type: ignore[arg-type]


def test_get_func_args():
    def f1(a, b, c):
        pass

    def f2(a, b=None, c=None):
        pass

    def f3(a, b=None, *, c=None):
        pass

    class A:
        def __init__(self, a: int, b: int, c: int):
            pass

        def method(self, a, b, c):
            pass

    class Callable:
        def __call__(self, a, b, c):
            pass

    a = A(1, 2, 3)
    cal = Callable()
    partial_f1 = functools.partial(f1, None)
    partial_f2 = functools.partial(f1, b=None)
    partial_f3 = functools.partial(partial_f2, None)
    # a positional value that happens to match the name of a free parameter
    partial_f4 = functools.partial(f1, "b")

    assert get_func_args(f1) == ["a", "b", "c"]
    assert get_func_args(f2) == ["a", "b", "c"]
    assert get_func_args(f3) == ["a", "b", "c"]
    assert get_func_args(A) == ["a", "b", "c"]
    assert get_func_args(a.method) == ["a", "b", "c"]
    assert get_func_args(partial_f1) == ["b", "c"]
    assert get_func_args(partial_f2) == ["a", "c"]
    assert get_func_args(partial_f3) == ["c"]
    assert get_func_args(partial_f4) == ["b", "c"]
    assert get_func_args(cal) == ["a", "b", "c"]
    assert get_func_args(object) == []
    assert get_func_args(str.split, stripself=True) == ["sep", "maxsplit"]
    assert get_func_args(" ".join, stripself=True) == ["iterable"]

    if sys.version_info >= (3, 13):
        assert get_func_args(operator.itemgetter(2), stripself=True) == ["obj"]
    else:
        try:
            inspect.signature(operator.itemgetter(2))
        except ValueError:
            expected = []
        else:
            # The interpreter returns a wrong signature
            expected = ["args", "kwargs"]
        assert get_func_args(operator.itemgetter(2), stripself=True) == expected

    # inspect.signature() fails for these
    assert get_func_args(type) == []
    assert get_func_args(max) == []


@pytest.mark.skipif(
    sys.version_info < (3, 14),
    reason="annotations are only lazily evaluated since Python 3.14 (PEP 649)",
)
def test_get_func_args_unresolvable_annotations():
    # dont_inherit=True, or the module's future import stringizes the annotations
    namespace: dict[str, Any] = {}
    exec(  # pylint: disable=exec-used
        compile(
            "def f(a: OnlyAtTypeCheckingTime, b: int = 1) -> OnlyAtTypeCheckingTime: pass",
            "<test>",
            "exec",
            dont_inherit=True,
        ),
        namespace,
    )
    assert get_func_args(namespace["f"]) == ["a", "b"]


def test_get_func_args_not_callable() -> None:
    with pytest.raises(TypeError, match="func must be callable, got 'int'"):
        get_func_args(1)  # type: ignore[arg-type]


def test_get_spec_not_callable() -> None:
    with pytest.raises(TypeError, match="is not callable"):
        get_spec(1)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("scrapy.Spider", True),
        ("scrapy", True),
        ("", False),
        ("scrapy Spider", False),
        ("scrapy.Spider\n", False),
        ("scrapy-Spider", False),
        (".scrapy", False),
        ("scrapy.", False),
        ("scrapy..Spider", False),
        ("scrapy.1Spider", False),
    ],
)
def test_looks_like_import_path(value: str, expected: bool) -> None:
    assert _looks_like_import_path(value) is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ([1, None, 3, 4], [1, 3, 4]),
        ((1, None, 3, 4), (1, 3, 4)),
        (
            {"one": 1, "none": None, "three": 3, "four": 4},
            {"one": 1, "three": 3, "four": 4},
        ),
    ],
)
def test_without_none_values(
    value: Mapping[_KT, _VT] | Iterable[_KT], expected: dict[_KT, _VT] | Iterable[_KT]
) -> None:
    assert without_none_values(value) == expected


@coroutine_test
async def test_as_async_generator():
    ag = _as_async_generator(range(42))
    results = [i async for i in ag]
    assert results == list(range(42))


@coroutine_test
async def test_collect_asyncgen():
    ag = _as_async_generator(range(42))
    results = await _collect_asyncgen(ag)
    assert results == list(range(42))
