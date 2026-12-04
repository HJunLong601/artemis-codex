"""验证源码安装必须编译前端，不能静默带入仓库中的旧页面。"""

import ast
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.fixture
def packaging():
    """仅加载资源打包函数，避免导入 setup.py 时执行 setuptools 安装命令。"""
    source = Path(__file__).resolve().parents[2] / "setup.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)]
    namespace = {"Path": Path, "shutil": shutil, "subprocess": subprocess, "os": __import__("os")}
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(source), "exec"), namespace)
    return namespace


@pytest.fixture
def source_tree(tmp_path):
    """创建同时含新版源码和旧内置资源的临时仓库，模拟 Git 安装输入。"""
    frontend = tmp_path / "apps" / "showcase_ui"
    (frontend / "src").mkdir(parents=True)
    (frontend / "package.json").write_text("{}", encoding="utf-8")
    (frontend / "package-lock.json").write_text("{}", encoding="utf-8")
    bundled = tmp_path / "artemis" / "resources" / "showcase_ui"
    bundled.mkdir(parents=True)
    (bundled / "index.html").write_text("old", encoding="utf-8")
    return tmp_path


def test_git_source_builds_frontend_before_selecting_assets(packaging, source_tree, monkeypatch):
    """Git 源码必须按锁文件安装依赖并编译，返回新产物而不是旧内置资源。"""
    frontend = source_tree / "apps" / "showcase_ui"
    output = frontend / "dist" / "frontend" / "browser"
    calls = []

    def run(command, *, cwd, check):
        """记录编译顺序，仅在构建命令成功时生成新版页面。"""
        assert cwd == frontend and check is True
        calls.append(command[1:])
        if command[1:] == ["run", "build"]:
            output.mkdir(parents=True)
            (output / "index.html").write_text("new", encoding="utf-8")

    monkeypatch.setattr(shutil, "which", lambda _name: "npm")
    monkeypatch.setattr(subprocess, "run", run)
    assert packaging["_showcase_dist"](source_tree) == output
    assert calls == [["ci"], ["run", "build"]]


def test_missing_npm_does_not_fall_back_to_old_assets(packaging, source_tree, monkeypatch):
    """缺少编译工具必须报错，不能让安装成功却继续显示旧页面。"""
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    with pytest.raises(RuntimeError, match="Node.js.*npm"):
        packaging["_showcase_dist"](source_tree)


def test_failed_build_does_not_use_existing_dist(packaging, source_tree, monkeypatch):
    """即使 dist 已存在，编译失败也不得把历史产物作为本次发布结果。"""
    output = source_tree / "apps" / "showcase_ui" / "dist"
    output.mkdir()
    (output / "index.html").write_text("stale", encoding="utf-8")

    def fail(command, **_kwargs):
        """模拟依赖安装或编译命令失败，保留真实子进程异常类型。"""
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(shutil, "which", lambda _name: "npm")
    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(RuntimeError, match="frontend"):
        packaging["_showcase_dist"](source_tree)


def test_sdist_uses_bundled_assets_without_node(packaging, source_tree, monkeypatch):
    """源码分发包不含前端源码，复用已构建资源且无需安装 Node/npm。"""
    shutil.rmtree(source_tree / "apps")
    monkeypatch.setattr(shutil, "which", lambda _name: pytest.fail("sdist must not invoke npm"))
    assert packaging["_showcase_dist"](source_tree) == (
        source_tree / "artemis" / "resources" / "showcase_ui"
    )
