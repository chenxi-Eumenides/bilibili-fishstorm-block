"""可插拔组件注册表。

三类扩展点：
- collector：输入 BV，输出 VideoCollection；
- scorer：输入账号证据，输出判定 dict；
- exporter：输入导出行，输出 bytes（自带默认文件名）。

内置实现通过装饰器注册；新增实现只需在对应包内定义并调用注册函数，
CLI 与 service 不需要改动。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Protocol

from .domain import VideoCollection


class Collector(Protocol):
    """采集器协议：一个实例可复用，按 BV 逐个采集。

    cursor 用于断点续跑；checkpoint 在每页完成后回调，供调用方持久化游标。
    """

    name: str

    def collect(
        self,
        bvid: str,
        *,
        cursor: dict | None = None,
        checkpoint: Callable[[dict], None] | None = None,
    ) -> VideoCollection: ...


class Scorer(Protocol):
    """评分器协议：不碰网络和数据库，纯函数式。"""

    name: str
    version: str

    def evaluate(self, account: dict) -> dict: ...


ExporterFn = Callable[..., bytes]


@dataclass(frozen=True)
class Exporter:
    """一个导出格式。

    - required_filename 非空：目标软件强制要求的文件名，直接使用；
    - 否则按 ``{software}_blocklist_{date}{suffix}{extension}`` 生成。
    """

    name: str
    software: str
    extension: str
    fn: ExporterFn
    required_filename: str | None = None
    suffix: str = ""


def exporter_filename(spec: Exporter, *, date: str) -> str:
    """按格式要求生成文件名。"""
    if spec.required_filename:
        return spec.required_filename
    return f"{spec.software}_blocklist_{date}{spec.suffix}{spec.extension}"


_COLLECTORS: dict[str, Callable[..., Collector]] = {}
_SCORERS: dict[str, Callable[..., Scorer]] = {}
_EXPORTERS: dict[str, Exporter] = {}


def register_collector(name: str) -> Callable[[Callable[..., Collector]], Callable[..., Collector]]:
    """注册采集器工厂；重名直接报错，避免静默覆盖。"""

    def deco(factory: Callable[..., Collector]) -> Callable[..., Collector]:
        if name in _COLLECTORS:
            raise ValueError(f"collector 已注册: {name}")
        _COLLECTORS[name] = factory
        return factory

    return deco


def register_scorer(name: str) -> Callable[[Callable[..., Scorer]], Callable[..., Scorer]]:
    """注册评分器工厂；重名直接报错。"""

    def deco(factory: Callable[..., Scorer]) -> Callable[..., Scorer]:
        if name in _SCORERS:
            raise ValueError(f"scorer 已注册: {name}")
        _SCORERS[name] = factory
        return factory

    return deco


def register_exporter(
    name: str,
    *,
    software: str,
    extension: str,
    required_filename: str | None = None,
    suffix: str = "",
) -> Callable[[ExporterFn], ExporterFn]:
    """注册导出格式。

    文件名规则：required_filename 优先；否则 {software}_blocklist_{date}{suffix}{extension}。
    """

    def deco(fn: ExporterFn) -> ExporterFn:
        if name in _EXPORTERS:
            raise ValueError(f"exporter 已注册: {name}")
        _EXPORTERS[name] = Exporter(
            name=name,
            software=software,
            extension=extension,
            fn=fn,
            required_filename=required_filename,
            suffix=suffix,
        )
        return fn

    return deco


def get_collector(name: str, **kwargs) -> Collector:
    """按名称创建采集器；未知名称时列出可用项。"""
    try:
        return _COLLECTORS[name](**kwargs)
    except KeyError:
        raise ValueError(f"未知 collector: {name}，可用: {sorted(_COLLECTORS)}") from None


def get_scorer(name: str, **kwargs) -> Scorer:
    """按名称创建评分器；未知名称时列出可用项。"""
    try:
        return _SCORERS[name](**kwargs)
    except KeyError:
        raise ValueError(f"未知 scorer: {name}，可用: {sorted(_SCORERS)}") from None


def get_exporter(name: str) -> Exporter:
    """按名称取导出格式；未知名称时列出可用项。"""
    try:
        return _EXPORTERS[name]
    except KeyError:
        raise ValueError(f"未知 exporter: {name}，可用: {sorted(_EXPORTERS)}") from None


def collector_names() -> Iterable[str]:
    """已注册的采集器名称。"""
    return tuple(sorted(_COLLECTORS))


def scorer_names() -> Iterable[str]:
    """已注册的评分器名称。"""
    return tuple(sorted(_SCORERS))


def exporter_names() -> Iterable[str]:
    """已注册的导出格式名称。"""
    return tuple(sorted(_EXPORTERS))
