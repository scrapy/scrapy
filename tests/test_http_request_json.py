from __future__ import annotations

import json
import warnings
from decimal import Decimal
from typing import Any
from unittest import mock

import pytest

from scrapy.http import JsonRequest
from tests.utils.bases.http_request import TestRequestBase


class TestJsonRequest(TestRequestBase):
    request_class = JsonRequest
    default_method = "GET"
    default_headers = {
        b"Content-Type": [b"application/json"],
        b"Accept": [b"application/json, text/javascript, */*; q=0.01"],
    }

    def test_data(self):
        r1 = self.request_class(url="http://www.example.com/")
        assert r1.body == b""

        body = b"body"
        r2 = self.request_class(url="http://www.example.com/", body=body)
        assert r2.body == body

        data = {
            "name": "value",
        }
        r3 = self.request_class(url="http://www.example.com/", data=data)
        assert r3.body == json.dumps(data).encode()

        # empty data
        r4 = self.request_class(url="http://www.example.com/", data=[])
        assert r4.body == json.dumps([]).encode()

    def test_data_method(self):
        # data is not passed
        r1 = self.request_class(url="http://www.example.com/")
        assert r1.method == "GET"

        body = b"body"
        r2 = self.request_class(url="http://www.example.com/", body=body)
        assert r2.method == "GET"

        data = {
            "name": "value",
        }
        r3 = self.request_class(url="http://www.example.com/", data=data)
        assert r3.method == "POST"

        # method passed explicitly
        r4 = self.request_class(url="http://www.example.com/", data=data, method="GET")
        assert r4.method == "GET"

        r5 = self.request_class(url="http://www.example.com/", data=[])
        assert r5.method == "POST"

    def test_body_data(self):
        """passing both body and data should result a warning"""
        body = b"body"
        data = {
            "name": "value",
        }
        with pytest.warns(UserWarning, match="data will be ignored"):
            r5 = self.request_class(url="http://www.example.com/", body=body, data=data)
        assert r5.body == body
        assert r5.method == "GET"

    def test_empty_body_data(self):
        """passing any body value and data should result a warning"""
        data = {
            "name": "value",
        }
        with pytest.warns(UserWarning, match="data will be ignored"):
            r6 = self.request_class(url="http://www.example.com/", body=b"", data=data)
        assert r6.body == b""
        assert r6.method == "GET"

    def test_body_none_data(self):
        data = {
            "name": "value",
        }
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "error", category=UserWarning, message="Both body and data passed"
            )
            r7 = self.request_class(url="http://www.example.com/", body=None, data=data)
        assert r7.body == json.dumps(data).encode()
        assert r7.method == "POST"

    def test_body_data_none(self):
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "error", category=UserWarning, message="Both body and data passed"
            )
            r8 = self.request_class(url="http://www.example.com/", body=None, data=None)
        assert r8.method == "GET"

    def test_dumps_sort_keys(self):
        """Test that sort_keys=True is passed to json.dumps by default"""
        data = {
            "name": "value",
        }
        with mock.patch("json.dumps", return_value=b"") as mock_dumps:
            self.request_class(url="http://www.example.com/", data=data)
            kwargs = mock_dumps.call_args[1]
            assert kwargs["sort_keys"] is True

    def test_dumps_kwargs(self):
        """Test that dumps_kwargs are passed to json.dumps"""
        data = {
            "name": "value",
        }
        dumps_kwargs = {
            "ensure_ascii": True,
            "allow_nan": True,
        }
        with mock.patch("json.dumps", return_value=b"") as mock_dumps:
            self.request_class(
                url="http://www.example.com/", data=data, dumps_kwargs=dumps_kwargs
            )
            kwargs = mock_dumps.call_args[1]
            assert kwargs["ensure_ascii"] is True
            assert kwargs["allow_nan"] is True

    def test_replace_data(self):
        data1 = {
            "name1": "value1",
        }
        data2 = {
            "name2": "value2",
        }
        r1 = self.request_class(url="http://www.example.com/", data=data1)
        r2 = r1.replace(data=data2)
        assert r2.body == json.dumps(data2).encode()

    def test_replace_sort_keys(self):
        """Test that replace provides sort_keys=True to json.dumps"""
        data1 = {
            "name1": "value1",
        }
        data2 = {
            "name2": "value2",
        }
        r1 = self.request_class(url="http://www.example.com/", data=data1)
        with mock.patch("json.dumps", return_value=b"") as mock_dumps:
            r1.replace(data=data2)
            kwargs = mock_dumps.call_args[1]
            assert kwargs["sort_keys"] is True

    def test_replace_dumps_kwargs(self):
        """Test that dumps_kwargs are provided to json.dumps when replace is called"""
        data1 = {
            "name1": "value1",
        }
        data2 = {
            "name2": "value2",
        }
        dumps_kwargs = {
            "ensure_ascii": True,
            "allow_nan": True,
        }
        r1 = self.request_class(
            url="http://www.example.com/", data=data1, dumps_kwargs=dumps_kwargs
        )
        with mock.patch("json.dumps", return_value=b"") as mock_dumps:
            r1.replace(data=data2)
            kwargs = mock_dumps.call_args[1]
            assert kwargs["ensure_ascii"] is True
            assert kwargs["allow_nan"] is True

    def test_replacement_both_body_and_data_warns(self):
        """Test that we get a warning if both body and data are passed"""
        body1 = None
        body2 = b"body"
        data1 = {
            "name1": "value1",
        }
        data2 = {
            "name2": "value2",
        }
        r1 = self.request_class(url="http://www.example.com/", data=data1, body=body1)

        with pytest.warns(UserWarning, match="data will be ignored"):
            r2 = r1.replace(data=data2, body=body2)
        assert r2.body == body2

    def test_replace_replacement_dumps_kwargs(self):
        data = {"value": Decimal("1.25")}
        dumps_kwargs = {"default": str}
        original = self.request_class(url="http://www.example.com/", data={"value": 1})
        replaced = original.replace(data=data, dumps_kwargs=dumps_kwargs)
        expected = self.request_class(
            url="http://www.example.com/", data=data, dumps_kwargs=dumps_kwargs
        )
        assert replaced.body == expected.body
        assert replaced.dumps_kwargs == expected.dumps_kwargs
        assert dumps_kwargs == {"default": str}
        assert replaced.dumps_kwargs is not dumps_kwargs

    def test_replace_data_keeps_original_dumps_kwargs(self):
        data = {"value": Decimal("1.25")}
        original = self.request_class(
            url="http://www.example.com/",
            data={"value": 1},
            dumps_kwargs={"default": str, "ensure_ascii": False},
        )
        original_kwargs = dict(original.dumps_kwargs)
        replaced = original.replace(data=data)
        assert (
            replaced.body
            == json.dumps(
                data, default=str, ensure_ascii=False, sort_keys=True
            ).encode()
        )
        assert replaced.dumps_kwargs == original_kwargs
        assert original.dumps_kwargs == original_kwargs
        assert (
            original.body
            == json.dumps(
                {"value": 1}, default=str, ensure_ascii=False, sort_keys=True
            ).encode()
        )

    def test_replace_dumps_kwargs_without_data(self):
        original = self.request_class(
            url="http://www.example.com/",
            data={"name": "value"},
            dumps_kwargs={"ensure_ascii": True},
        )
        original_body = original.body
        original_kwargs = dict(original.dumps_kwargs)
        new_kwargs = {"ensure_ascii": False, "allow_nan": False}
        replaced = original.replace(dumps_kwargs=new_kwargs)
        assert replaced.body == original_body
        assert replaced.dumps_kwargs["ensure_ascii"] is False
        assert replaced.dumps_kwargs["allow_nan"] is False
        assert replaced.dumps_kwargs["sort_keys"] is True
        assert original.body == original_body
        assert original.dumps_kwargs == original_kwargs
        assert new_kwargs == {"ensure_ascii": False, "allow_nan": False}

    def test_replace_body_and_data_with_dumps_kwargs(self):
        original = self.request_class(
            url="http://www.example.com/", data={"name": "value"}
        )
        with pytest.warns(UserWarning, match="data will be ignored"):
            replaced = original.replace(
                body=b'{"kept": true}',
                data={"value": Decimal("1.25")},
                dumps_kwargs={"default": str},
            )
        assert replaced.body == b'{"kept": true}'
        assert replaced.dumps_kwargs["default"] is str

    @pytest.mark.parametrize("dumps_kwargs", [None, {}])
    def test_replace_empty_dumps_kwargs(self, dumps_kwargs: dict[str, Any] | None):
        data = {"b": 1, "a": 1}
        original = self.request_class(
            url="http://www.example.com/",
            data={"value": 1},
            dumps_kwargs={"ensure_ascii": False, "default": str},
        )
        original_kwargs = dict(original.dumps_kwargs)
        replaced = original.replace(data=data, dumps_kwargs=dumps_kwargs)
        expected = self.request_class(
            url="http://www.example.com/", data=data, dumps_kwargs=dumps_kwargs
        )
        assert replaced.body == expected.body
        assert replaced.dumps_kwargs == expected.dumps_kwargs
        assert original.dumps_kwargs == original_kwargs

    def test_replace_does_not_mutate_original_dumps_kwargs(self):
        dumps_kwargs = {"default": str, "ensure_ascii": False}
        original = self.request_class(
            url="http://www.example.com/",
            data={"value": Decimal("1.25")},
            dumps_kwargs=dumps_kwargs,
        )
        original_kwargs = original.dumps_kwargs
        snapshot = dict(original_kwargs)
        replacement_kwargs = {"indent": 2}
        replaced = original.replace(
            data={"b": 2, "a": 1},
            dumps_kwargs=replacement_kwargs,
        )
        assert original.dumps_kwargs is original_kwargs
        assert original.dumps_kwargs == snapshot
        assert dumps_kwargs == {"default": str, "ensure_ascii": False}
        assert replacement_kwargs == {"indent": 2}
        assert replaced.dumps_kwargs is not original.dumps_kwargs
        assert replaced.dumps_kwargs is not replacement_kwargs

    def test_replace_cls_uses_subclass_dumps(self):
        class CustomJsonRequest(JsonRequest):
            def _dumps(self, data: Any) -> str:
                return super()._dumps({"payload": data})

        original = self.request_class(url="http://www.example.com/", data={"value": 1})
        data = {"value": Decimal("1.25")}
        dumps_kwargs = {"default": str}
        replaced = original.replace(
            cls=CustomJsonRequest, data=data, dumps_kwargs=dumps_kwargs
        )
        expected = CustomJsonRequest(
            url="http://www.example.com/",
            data=data,
            dumps_kwargs=dumps_kwargs,
            method=original.method,
        )
        assert isinstance(replaced, CustomJsonRequest)
        assert replaced.body == expected.body
        assert replaced.dumps_kwargs == expected.dumps_kwargs
