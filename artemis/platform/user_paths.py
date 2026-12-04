"""各平台共用的 ARTEMIS 用户数据路径，所有启动方式只写一个根目录。"""

from pathlib import Path


class UserDataPaths:
    """将配置、任务、缓存和日志集中到当前用户的 ~/.artemis。"""

    def __init__(self):
        """保存当前用户主目录；测试可替换 _home，不受项目工作目录影响。"""
        self._home = Path.home()

    @property
    def data_dir(self) -> Path:
        """返回唯一持久数据根目录；首次创建时仅当前用户可访问其中的凭据和历史。"""
        path = self._home / ".artemis"
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        return path

    @property
    def config_dir(self) -> Path:
        """配置与凭据直接保存在数据根目录，供 CLI、MCP 和后台共同读取。"""
        return self.data_dir

    @property
    def cache_dir(self) -> Path:
        """返回根目录中的 .cache，视觉缓存和统计共用此目录。"""
        path = self.data_dir / ".cache"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def logs_dir(self) -> Path:
        """返回根目录中的 logs，不再另写系统 Library/XDG 日志目录。"""
        path = self.data_dir / "logs"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def temp_dir(self, subfolder: str | None = None) -> Path:
        """返回根目录中的 tmp；subfolder 为可选相对子目录，禁止越出 tmp。"""
        base = self.data_dir / "tmp"
        target = base / subfolder if subfolder else base
        if not target.resolve().is_relative_to(base.resolve()):
            raise ValueError("ARTEMIS temporary directory must stay inside ~/.artemis/tmp")
        target.mkdir(parents=True, exist_ok=True)
        return target

    def resolve_app_dir(self) -> Path:
        """兼容原路径接口，始终返回同一用户数据根目录。"""
        return self.data_dir
