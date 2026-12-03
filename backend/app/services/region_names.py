"""Strict Chinese province-name matching keys for corrections.

Codes and English names come from the model input
``gcam-china/province_names_mappings.csv`` (columns ``province`` and
``province.name``).  Only the 31 mainland provincial-level units are covered;
Hong Kong and Macau are separate regions in that file and stay unmapped.
Unknown names are returned unchanged so they can only match the same unknown
spelling, never a province code.  Matching is exact after NFKC/whitespace
normalisation: there is no suffix trimming, substring or fuzzy matching, so
similar names such as 山西 (SX) and 陕西 (SN) cannot collapse.
"""
from __future__ import annotations

import unicodedata
from typing import Any

PROVINCE_ALIASES: dict[str, tuple[str, ...]] = {
    "AH": ("安徽", "安徽省"),
    "BJ": ("北京", "北京市"),
    "CQ": ("重庆", "重庆市"),
    "FJ": ("福建", "福建省"),
    "GD": ("广东", "广东省"),
    "GS": ("甘肃", "甘肃省"),
    "GX": ("广西", "广西壮族自治区"),
    "GZ": ("贵州", "贵州省"),
    "HA": ("河南", "河南省"),
    "HB": ("湖北", "湖北省"),
    "HE": ("河北", "河北省"),
    "HI": ("海南", "海南省"),
    "HL": ("黑龙江", "黑龙江省"),
    "HN": ("湖南", "湖南省"),
    "JL": ("吉林", "吉林省"),
    "JS": ("江苏", "江苏省"),
    "JX": ("江西", "江西省"),
    "LN": ("辽宁", "辽宁省"),
    "NM": ("内蒙古", "内蒙古自治区"),
    "NX": ("宁夏", "宁夏回族自治区"),
    "QH": ("青海", "青海省"),
    "SC": ("四川", "四川省"),
    "SD": ("山东", "山东省"),
    "SH": ("上海", "上海市"),
    "SN": ("陕西", "陕西省"),
    "SX": ("山西", "山西省"),
    "TJ": ("天津", "天津市"),
    "XJ": ("新疆", "新疆维吾尔自治区"),
    "XZ": ("西藏", "西藏自治区"),
    "YN": ("云南", "云南省"),
    "ZJ": ("浙江", "浙江省"),
}

PROVINCE_CODES: tuple[str, ...] = tuple(PROVINCE_ALIASES)


def _norm_name(value: Any) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).casefold().split())


_ALIAS_TO_CODE = {
    _norm_name(alias): code.casefold()
    for code, aliases in PROVINCE_ALIASES.items()
    for alias in (code, *aliases)
}


def province_code(value: Any) -> str | None:
    """Return the project province code for an exact code/short/full name."""
    return _ALIAS_TO_CODE.get(_norm_name(value))


def region_match_key(value: Any) -> str:
    """Canonical region key used only for matching, never for display."""
    norm = _norm_name(value)
    return _ALIAS_TO_CODE.get(norm, norm)
