"""发布类型升级（beta → release）的候选选择规则。

和 ``selection.py`` 一样，这里只做纯计算：不认识 i18n、不认识退出码、不发请求。适配器
把平台数据翻译成 :class:`Entry`，拿回 :class:`Scan` 之后再把 ``release_id`` 映射回自己
的行（标签 ID 之类的平台私有数据不进共享模型）。

规则只有四条，都是“减少候选”的，而不是“猜”的：

* **R0 最新**：对每个 ``(项目, MC 版本, loader)`` 只取发布时间最新的那个发布。同一个
  发布可以同时是多个 ``(版本, loader)`` 的最新，最终只算一条候选。
* **R1 渠道**：当前发布类型必须落在来源渠道集合里（命令行 ``--version-types``）。
* **R2 方向**：只允许升级，由参数解析阶段校验，这里不再重复判断。
* **R3 年龄**：最新那次发布必须早于 ``--min-age`` 解析出的截止时刻，也就是“已经放了
  足够久”。晚于它的流整条跳过。

最新那次发布已经是目标渠道时**跳过整条流**，不向更老的发布回落：那正是“历史 beta
不要被批量刷成 release”的意思。R3 同理：一个昨天刚发的 beta 说明这条流还在活跃，
即使更早的 beta 已经“够老”，也不该拿旧的顶上。

为什么按 loader 分流出而不用“时间相近算一批”这种启发式：CurseForge 没有发布组字段，
而 Forge/Fabric 双发时文件名通常不同，按名字归组会在最常见的场景下失效；按发布时间
归组则会把两个真正不同的版本并成一批。loader 是数据本身就有的标签，精确、可测。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable, Sequence

from .util import CHANNEL_RANK

#: 跳过原因。前四个出现在扫描阶段，后两个出现在写入前的复查阶段。
SKIP_ALREADY_TARGET = "latest_already_target"
SKIP_OTHER_CHANNEL = "latest_other_channel"
SKIP_TOO_RECENT = "published_too_recent"
SKIP_UNDATED = "undated"
SKIP_NO_LONGER_LATEST = "no_longer_latest"
SKIP_CHANGED_SINCE_SCAN = "changed_since_scan"


@dataclass(frozen=True)
class Entry:
    """一个平台上的一次发布，已经归一成共享层能理解的样子。"""

    release_id: str
    label: str
    channel: str
    tags: frozenset[str]
    #: 归一化后的 loader 集合，保证非空（见 ``util.normalize_loaders``）。
    loaders: frozenset[str]
    published: datetime | None = None
    #: 平台原生的标签 ID（CurseForge 用来原样回传）；不需要的平台留空。
    tag_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class Pick:
    """一条入选的发布，以及它究竟是哪些 ``(版本, loader)`` 的最新。"""

    entry: Entry
    latest_for: tuple[tuple[str, str], ...]


@dataclass
class Scan:
    """一次扫描的结果：候选、跳过原因计数、每条流的明细（供展示和 --json）。"""

    picks: list[Pick] = field(default_factory=list)
    skips: Counter = field(default_factory=Counter)
    #: version -> loader -> {"published": n, "candidates": n, <跳过原因>: n}
    streams: dict[str, dict[str, dict[str, int]]] = field(default_factory=dict)

    def merge(self, other: "Scan") -> None:
        self.picks.extend(other.picks)
        self.skips.update(other.skips)
        for version, loaders in other.streams.items():
            bucket = self.streams.setdefault(version, {})
            for loader, counts in loaders.items():
                target = bucket.setdefault(loader, {})
                for name, value in counts.items():
                    target[name] = target.get(name, 0) + value

    def as_dict(self) -> dict:
        return {
            version: {loader: dict(counts) for loader, counts in loaders.items()}
            for version, loaders in self.streams.items()
        }


def _id_key(release_id: str) -> tuple:
    """给平局一个确定性的次序：数字 ID 按数值比，其余按字符串。

    只用发布时间排序时，同一秒上传的两个文件谁“最新”就看平台返回的顺序，同一份数据
    两次跑可能选出不同的那一个——对一个写线上数据的工具来说，不可复现本身就是 bug。
    """
    text = str(release_id)
    if text.isdigit():
        return (0, int(text), "")
    return (1, 0, text)


def _order(entry: Entry) -> tuple:
    return (entry.published, _id_key(entry.release_id))


def select(
    entries: Sequence[Entry],
    versions: Iterable[str],
    source_channels: frozenset[str] | None,
    target_channel: str,
    published_before: datetime | None = None,
) -> Scan:
    """按 R0/R1/R3 选出该升级的发布；每个 ``(版本, loader)`` 最多一条。

    ``published_before`` 是 ``--min-age`` 解析出的绝对截止时刻：最新一次发布晚于它
    （还没“放够久”）时整条流跳过。None 表示不按年龄筛。
    """
    sources = frozenset(source_channels or ())
    scan = Scan()
    # release_id -> 它赢下的 (版本, loader)；保持首次出现的顺序，最后统一排序。
    picked: dict[str, Pick] = {}

    for version in versions:
        carrying = [entry for entry in entries if version in entry.tags]
        if not carrying:
            # 该项目根本没为这个版本发过东西。这是常态，不算“跳过”，否则噪音爆炸。
            continue
        loaders = sorted({loader for entry in carrying for loader in entry.loaders})
        for loader in loaders:
            stream = [entry for entry in carrying if loader in entry.loaders]
            counts = scan.streams.setdefault(version, {}).setdefault(loader, {})
            counts["published"] = len(stream)
            counts["candidates"] = 0

            dated = [entry for entry in stream if entry.published is not None]
            if not dated:
                counts[SKIP_UNDATED] = counts.get(SKIP_UNDATED, 0) + 1
                scan.skips[SKIP_UNDATED] += 1
                continue

            newest = max(dated, key=_order)
            if newest.channel == target_channel:
                counts[SKIP_ALREADY_TARGET] = counts.get(SKIP_ALREADY_TARGET, 0) + 1
                scan.skips[SKIP_ALREADY_TARGET] += 1
                continue
            if CHANNEL_RANK.get(newest.channel, -1) > CHANNEL_RANK.get(target_channel, 99):
                # 防御性：命令行在解析阶段就禁止了降级，这里再挡一次，免得将来有
                # 别的调用方绕过参数校验把 release 批量降成 beta。
                counts[SKIP_OTHER_CHANNEL] = counts.get(SKIP_OTHER_CHANNEL, 0) + 1
                scan.skips[SKIP_OTHER_CHANNEL] += 1
                continue
            if newest.channel not in sources:
                # 渠道更低（例如来源是 beta、最新却是 alpha），或者平台没给渠道。
                counts[SKIP_OTHER_CHANNEL] = counts.get(SKIP_OTHER_CHANNEL, 0) + 1
                scan.skips[SKIP_OTHER_CHANNEL] += 1
                continue
            if published_before is not None and newest.published > published_before:
                # 才发的 beta 还没“证明自己”：等它放够久再来，且不向更老的发布回落。
                counts[SKIP_TOO_RECENT] = counts.get(SKIP_TOO_RECENT, 0) + 1
                scan.skips[SKIP_TOO_RECENT] += 1
                continue

            counts["candidates"] += 1
            pair = (version, loader)
            existing = picked.get(newest.release_id)
            if existing is None:
                picked[newest.release_id] = Pick(newest, (pair,))
            elif pair not in existing.latest_for:
                picked[newest.release_id] = Pick(
                    existing.entry, existing.latest_for + (pair,)
                )

    scan.picks = sorted(picked.values(), key=lambda pick: _id_key(pick.entry.release_id))
    return scan


def still_latest(
    entries: Sequence[Entry],
    pairs: Iterable[tuple[str, str]],
    release_id: str,
    tags: Iterable[str],
    tag_ids: Iterable[int] = (),
) -> str | None:
    """写入前复查：这条候选还成立吗？成立返回 None，否则返回跳过原因。

    扫描到写入之间可能有人发了新文件。此时回写会把“已经被超越的版本”标成 release，
    CurseForge 上更糟：整表回写用的是扫描时的标签快照，会盖掉别人的改动。
    """
    wanted = frozenset(tags)
    wanted_ids = tuple(tag_ids)
    for version, loader in pairs:
        stream = [
            entry
            for entry in entries
            if version in entry.tags
            and loader in entry.loaders
            and entry.published is not None
        ]
        if not stream:
            return SKIP_NO_LONGER_LATEST
        newest = max(stream, key=_order)
        if newest.release_id != str(release_id):
            return SKIP_NO_LONGER_LATEST
        if newest.tags != wanted:
            return SKIP_CHANGED_SINCE_SCAN
        if wanted_ids and newest.tag_ids and tuple(newest.tag_ids) != wanted_ids:
            return SKIP_CHANGED_SINCE_SCAN
    return None
