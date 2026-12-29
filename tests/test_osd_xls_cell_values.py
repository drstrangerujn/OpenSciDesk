"""An .xls preview shows the same values as the .xlsx preview of the same table."""

from __future__ import annotations

import base64
import zlib
from datetime import timedelta
from types import SimpleNamespace

import pytest

from openscidesk.preview import tabular

# Written with xlwt: one header row and one row of typed cells.
WORKBOOK = (
    "eNrtWFtIFFEY/mZmZy/jZdcrarCIoJUpFL2UoGth6cuKJXazqFU3Fd1V1g2sh7LMxyDqqehFsNuL"
    "XR66UEFBDz0ERj0EQaAGvfgUFPSgTv/5Z3ZadQM3SijmW85/zvedc+b8c84/Z87Om6mc6fF7JTNY"
    "hjooWNQ9cCZpEiVPgvhA9bouioncTUm38U/B46aFdKp4kvXaJdZQrPcMZNx1vCALzFI6jEE0D0TD"
    "pWuInexDSBI+1JKVcI2UbBSzV7lsO9nmsb3DLZ+yrWflAttaajstHcJUoLlymxnFB+QyrsuGuO5D"
    "7vOBlS0owCsRxWcuSkZbFTtivaF+u2JFhd+RiQlQ0DSGo+GY4F5chwYcJFQHg9UNDX5HEW7QAiVJ"
    "pU1NNcFgTWur35GFm2LL+Clk4JaIv/aeIzWRyDTyiUzgm14KfE3sOs9LbX1tdQmkf1+qu36huykA"
    "UukeioJUukYRkErPoJpUeiYFyHL9suwARqAf401ijMbarhpxGppHG3UBJ2rUFYqHqWooHooMEo33"
    "RsKUHe8PdVNgRxWgNxonO9gpbHxY2HAsRj16Bk7EhlSj6WZqO6yJFyFvnL4lG2cWbyiZZLvg5XIO"
    "bys+mpn521/eBjtaAkdZGeGXpfFKLRd3AB1nRQ/qnM01MtsMSpVc3sT2HF91HZdL2ObT80h5RUuB"
    "Wdg9ym3Oc20FjbOV8S6wPqm8gcpjc3se+cc+BTZSebJx5lT+5PvAOMpoBruov/iNokqqkq5eEXgc"
    "SOSSuf1+ZFu8Yit2yz7Td908N3ixIDYGQg5bg4nZkSwmm3NlMIWYYjEHMYfFVGKqxZzEnBZzEXNZ"
    "zE3MbTEPMY/FNGKa6a20zNvTssZaLu6/lKHQiojZyEOVt2nfpfLP9YYi09y3MWYDquwmReE7eoYi"
    "ssLnOUXcsZ+uVIBu9nWBI1t4KVbW6CW8rJSMMT0oRLucqNF4vurkXDzgcKhPOoxpsGHDhg0bNmzY"
    "+C1I5lFTMc7IfLBy8kHK+K6zQGnR/kzy32IvBugXpz9VuxClPIaTacVPIVQpcS1plX0S3wsF9tPo"
    "MfShg/3oSzt+6a+IlHw/q+7o+3OPULrjL6bj518e/weUGRv1"
)

# The cell types and error codes of the BIFF format, as xlrd names them.
XLRD = SimpleNamespace(
    XL_CELL_DATE=3,
    XL_CELL_BOOLEAN=4,
    XL_CELL_ERROR=5,
    error_text_from_code={0x07: "#DIV/0!", 0x2A: "#N/A"},
)


def _shown(ctype: int, value, datemode: int = 0) -> str:
    cell = SimpleNamespace(ctype=ctype, value=value)
    return str(tabular._xls_value(XLRD, cell, datemode))


@pytest.mark.parametrize(
    ("ctype", "value", "expected"),
    [
        (3, 45356.0, "2024-03-05 00:00:00"),
        (3, 45356.57303240741, "2024-03-05 13:45:10"),
        (3, 0.5729166666666666, "13:45:00"),
        (3, 1.5, str(timedelta(hours=36))),
        (3, 1e12, "1000000000000"),  # not a date: stays a number
        (4, 1, "True"),
        (4, 0, "False"),
        (5, 0x2A, "#N/A"),
        (5, 0x07, "#DIV/0!"),
        (2, 7.0, "7"),
        (2, 2.5, "2.5"),
        (1, "42", "42"),
        (0, "", ""),
    ],
)
def test_a_cell_is_shown_by_its_type(ctype, value, expected) -> None:
    assert _shown(ctype, value) == expected


def test_workbooks_from_old_macs_count_from_1904() -> None:
    assert _shown(3, 43894.0, datemode=1) == "2024-03-05 00:00:00"


def test_a_real_workbook(tmp_path) -> None:
    pytest.importorskip("xlrd")
    path = tmp_path / "table.xls"
    path.write_bytes(zlib.decompress(base64.b64decode(WORKBOOK)))
    names, _index, rows, full, total = tabular._workbook(path, "table.xls", None)
    assert (names, full, total) == (["a"], True, 1)
    assert dict(zip(*rows)) == {
        "date": "2024-03-05 00:00:00",
        "stamp": "2024-03-05 13:45:10",
        "time": "13:45:00",
        "flag": "True",
        "n": "2.5",
        "int": "7",
        "pct": "0.25",
        "txt": "x",
        "err": "#N/A",
        "hours": "1 day, 12:00:00",
        "flag0": "False",
    }
