"""DEP-1: 配置モジュール集合の生バイトハッシュとクリーン配置検証。

配置対象は呼び出し側が相対パスで明示する。本部品は実機への書込・
プロセス起動・ネットワーク接続を行わず、明示された Python モジュール
集合から決定論的なマニフェストを作ることと、展開先がその集合ちょうど
であることの読み取り専用検証だけを担う。

BOM・CR（CRLF を含む）・UTF-8 でない本文・構文エラー・標準ライブラリ
でも配置集合内でもない import は fail-closed で拒否する。展開先検証では
不足・余剰（``__pycache__`` や ``.pyc`` を含む）・シンボリックリンク・
バイト列の変更をすべて拒否する。実際の配置対象一覧の確定、場中差し替え
禁止や旧プロセス停止確認を含む運用手順、実機配置は本部品の範囲外。
"""
from __future__ import annotations

import ast
import hashlib
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterable, Tuple

_BOM = b"\xef\xbb\xbf"


@dataclass(frozen=True)
class DeploymentManifest:
    files: Tuple[Tuple[str, str], ...]
    set_hash: str


def _root(root) -> Path:
    path = Path(root)
    if path.is_symlink() or not path.is_dir():
        raise ValueError("root must be an existing non-symlink directory")
    return path


def _relative_paths(relative_paths: Iterable[str]) -> Tuple[str, ...]:
    if isinstance(relative_paths, (str, bytes)):
        raise ValueError("relative_paths must be an iterable of paths")
    paths = tuple(relative_paths)
    if not paths:
        raise ValueError("relative_paths must not be empty")
    for value in paths:
        if not isinstance(value, str) or not value or "\\" in value:
            raise ValueError(f"invalid deployment path: {value!r}")
        pure = PurePosixPath(value)
        if (pure.is_absolute() or str(pure) != value
                or any(part in ("", ".", "..") for part in pure.parts)
                or pure.suffix != ".py"):
            raise ValueError(f"invalid deployment path: {value!r}")
    if len(set(paths)) != len(paths):
        raise ValueError("relative_paths contains duplicates")
    return tuple(sorted(paths))


def _module_exists(dotted: str, deployed: frozenset) -> bool:
    base = dotted.replace(".", "/")
    return f"{base}.py" in deployed or f"{base}/__init__.py" in deployed


def _check_absolute_import(dotted: str, deployed: frozenset, source: str):
    top = dotted.split(".")[0]
    if top in sys.stdlib_module_names:
        return
    if not _module_exists(dotted, deployed):
        raise ValueError(f"{source}: import outside deployment set: {dotted}")


def _check_imports(tree: ast.AST, source: str, deployed: frozenset):
    package = PurePosixPath(source).parts[:-1]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _check_absolute_import(alias.name, deployed, source)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                if not node.module:
                    raise ValueError(f"{source}: invalid absolute import")
                _check_absolute_import(node.module, deployed, source)
                continue
            if node.level - 1 >= len(package):
                raise ValueError(f"{source}: relative import escapes package")
            base = package[:len(package) - (node.level - 1)]
            target = ".".join(base + tuple(node.module.split("."))) \
                if node.module else ".".join(base)
            if not _module_exists(target, deployed):
                raise ValueError(
                    f"{source}: import outside deployment set: {target}")


def _set_hash(files: Tuple[Tuple[str, str], ...]) -> str:
    digest = hashlib.sha256()
    for path, file_hash in files:
        digest.update(path.encode("utf-8"))
        digest.update(b"\0")
        digest.update(file_hash.encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def build_deployment_manifest(root, relative_paths) -> DeploymentManifest:
    """明示された配置集合の生バイトから決定論的マニフェストを作る。"""
    base = _root(root)
    paths = _relative_paths(relative_paths)
    deployed = frozenset(paths)
    files = []
    for relative in paths:
        path = base.joinpath(*PurePosixPath(relative).parts)
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"deployment file missing or symlink: {relative}")
        data = path.read_bytes()
        if data.startswith(_BOM):
            raise ValueError(f"{relative}: UTF-8 BOM is not allowed")
        if b"\r" in data:
            raise ValueError(f"{relative}: CR/CRLF is not allowed")
        try:
            text = data.decode("utf-8")
            tree = ast.parse(text, filename=relative)
        except (UnicodeDecodeError, SyntaxError) as exc:
            raise ValueError(f"{relative}: invalid Python source") from exc
        _check_imports(tree, relative, deployed)
        files.append((relative, hashlib.sha256(data).hexdigest()))
    entries = tuple(files)
    return DeploymentManifest(files=entries, set_hash=_set_hash(entries))


def verify_deployment(root, manifest: DeploymentManifest) -> None:
    """展開先がマニフェストの集合・バイト列ちょうどでなければ拒否する。"""
    if not isinstance(manifest, DeploymentManifest):
        raise ValueError("manifest must be a DeploymentManifest")
    base = _root(root)
    expected_paths = _relative_paths(path for path, _ in manifest.files)
    if tuple(path for path, _ in manifest.files) != expected_paths:
        raise ValueError("manifest files must be sorted by path")
    if manifest.set_hash != _set_hash(manifest.files):
        raise ValueError("manifest set_hash does not match its files")

    actual = []
    for path in base.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"symlink in deployment: {path.relative_to(base)}")
        if path.is_file():
            actual.append(path.relative_to(base).as_posix())
        elif not path.is_dir():
            raise ValueError(f"non-regular entry in deployment: {path}")
    if tuple(sorted(actual)) != expected_paths:
        raise ValueError(
            f"deployment file set mismatch: expected {expected_paths!r}, "
            f"actual {tuple(sorted(actual))!r}")
    rebuilt = build_deployment_manifest(base, expected_paths)
    if rebuilt != manifest:
        raise ValueError("deployment bytes do not match manifest")
