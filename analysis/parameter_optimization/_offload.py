"""#60：把同步 fitness 移出事件循环，供 GA/BO 既有的 __await__ 分支直接消费。

GA/BO 本体只解一层 awaitable，故协程函数必须原样返回——否则 to_thread 会把
「调用协程函数」搬进线程，返回的仍是未启动的内层协程，float() 失败后被判 -inf。
"""
import asyncio
import inspect
from functools import partial


def offload_fitness(fn):
    """同步 fn → 线程 offload 包装；None 与协程函数原样返回。"""
    if fn is None or inspect.iscoroutinefunction(fn):
        return fn
    return partial(asyncio.to_thread, fn)