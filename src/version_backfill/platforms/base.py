"""平台适配器接口。

新增平台时实现本模块的 PlatformAdapter 子类，并用 platforms.registry.register
注册即可；共享的命令行、展示、确认、汇总逻辑不需要改动。
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from ..models import Candidate, Project, Query


class PlatformError(Exception):
    """平台无法继续（缺少凭据、接口变更、权限不足等）。"""


class PlatformAdapter(ABC):
    key: str = ""
    title: str = ""

    def __init__(self, args) -> None:
        self.args = args
        self.account = ""
        # 本次任务中该平台实际要处理的版本；默认取命令行传入的全部目标。
        self.targets: list[str] = list(getattr(args, "targets", ()) or ())

    @classmethod
    def add_arguments(cls, parser) -> None:
        """在共享 CLI 中注册平台专属参数（可选）。"""

    @abstractmethod
    def prepare(self) -> str:
        """校验凭据并返回账号描述；失败时抛 PlatformError。"""

    @abstractmethod
    def projects(self) -> list[Project]:
        """列出当前账号下的项目。"""

    @abstractmethod
    def candidates(self, project: Project, query: Query) -> list[Candidate]:
        """找出该项目下需要补标签的版本/文件。"""

    @abstractmethod
    def apply(self, candidate: Candidate) -> None:
        """执行修改。"""

    @abstractmethod
    def verify(self, candidate: Candidate) -> bool:
        """读回校验修改是否生效。"""

    def ensure_write(self, interactive: bool) -> None:
        """确认具备写入能力；缺少令牌时可交互询问。"""

    def known_versions(self) -> frozenset[str] | None:
        """平台上当前可写的版本标签；None 表示无法预校验，交给写入阶段判断。"""
        return None

    def describe_environment(self, candidate: Candidate) -> str:
        """返回平台特有的补充说明（例如 CurseForge 的 environment）。"""
        return ""
