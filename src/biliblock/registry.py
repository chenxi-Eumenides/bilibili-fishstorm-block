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
    """采集器协议：一个实例可复用，按 BV 逐个采集。"""

    name: str

    def collect(self, bvid: str) -> VideoCollection: ...


class Scorer(Protocol):
    """评分器协议：不碰网络和数据库，纯函数式。"""

    name: str
    version: str

    def evaluate(self, account: dict) -> dict: ...


ExporterFn = Callable[..., bytes]


@dataclass(frozen=True)
class Exporter:
    """一个导出格式：名称、默认文件名、格式化函数。"""

    name: str
    filename: str
    fn: ExporterFn


_COLLECTORS: dict[str, Callable[..., Collector]] = {}
_SCORERS: dict[str, Callable[..., Scorer]] = {}
_EXPORTERS: dict[str, Exporter] = {}


def register_collector(name: str) -> Callable[[Callable[..., Collector]], Callable[..., Collector]]:
    def deco(factory: Callable[..., Collector]) -> Callable[..., Collector]:
        if name in _COLLECTORS:
            raise ValueError(f"collector 已注册: {name}")
        _COLLECTORS[name] = factory
        return factory

    return deco


def register_scorer(name: str) -> Callable[[Callable[..., Scorer]], Callable[..., Scorer]]:
    def deco(factory: Callable[..., Scorer]) -> Callable[..., Scorer]:
        if name in _SCORERS:
            raise ValueError(f"scorer 已注册: {name}")
        _SCORERS[name] = factory
        return factory

    return deco


def register_exporter(name: str, filename: str) -> Callable[[ExporterFn], ExporterFn]:
    def deco(fn: ExporterFn) -> ExporterFn:
        if name in _EXPORTERS:
            raise ValueError(f"exporter 已注册: {name}")
        _EXPORTERS[name] = Exporter(name=name, filename=filename, fn=fn)
        return fn

    return deco


def get_collector(name: str, **kwargs) -> Collector:
    try:
        return _COLLECTORS[name](**kwargs)
    except KeyError:
        raise ValueError(f"未知 collector: {name}，可用: {sorted(_COLLECTORS)}") from None


def get_scorer(name: str, **kwargs) -> Scorer:
    try:
        return _SCORERS[name](**kwargs)
    except KeyError:
        raise ValueError(f"未知 scorer: {name}，可用: {sorted(_SCORERS)}") from None


def get_exporter(name: str) -> Exporter:
    try:
        return _EXPORTERS[name]
    except KeyError:
        raise ValueError(f"未知 exporter: {name}，可用: {sorted(_EXPORTERS)}") from None


def collector_names() -> Iterable[str]:
    return tuple(sorted(_COLLECTORS))


def scorer_names() -> Iterable[str]:
    return tuple(sorted(_SCORERS))


def exporter_names() -> Iterable[str]:
    return tuple(sorted(_EXPORTERS))
