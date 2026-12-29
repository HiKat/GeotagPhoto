"""写真の取り込み先の照合と、上書きしない保存処理。"""

import os
import shutil
import stat
import time
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path


_SHARING_VIOLATION = 32
_RETRY_DELAYS = (0.5, 1, 2, 4)


class ImportConflictError(FileExistsError):
    """コピー元と、衝突した保存先をまとめて報告する。"""


class ImportFileLockedError(Exception):
    """再試行後も保存できず、未保存の一時コピーを保持する必要がある。"""

    def __init__(self, staged: Path, target: Path, error: OSError):
        super().__init__(f"{len(_RETRY_DELAYS)}回の再試行後もファイルが使用中です。{error}")
        self.staged = staged
        self.target = target


def find_import_sources(source: Path, destination: Path, extensions: set[str]) -> list[Path]:
    """取り込み元に取り込み先が含まれる場合は、過去の出力を再走査しない。"""

    def report_error(error: OSError) -> None:
        raise error

    sources = []
    for root, subdirs, names in os.walk(source, onerror=report_error):
        directory = Path(root)
        subdirs[:] = [name for name in subdirs if directory / name != destination]
        for name in names:
            path = directory / name
            if path.suffix.lower() in extensions and path.is_file():
                sources.append(path)
    return sources


def check_destinations(plan: list[tuple[Path, Path]]) -> None:
    """入力同士と既存のファイル・ディレクトリを、保存先ごとに照合する。"""

    grouped = defaultdict(list)
    for source, target in plan:
        grouped[(target.parent, target.name.casefold())].append((source, target))

    # 同じディレクトリは一度だけ走査する。リンク先がない項目も上書きしない。
    existing = defaultdict(list)
    for directory in dict.fromkeys(parent for parent, _ in grouped):
        try:
            paths = list(directory.iterdir())
        except FileNotFoundError:
            continue  # 初めて使う撮影日など、作成前のフォルダー
        for path in paths:
            key = (directory, path.name.casefold())
            if key in grouped:
                existing[key].append(path)

    conflicts = []
    for key, items in grouped.items():
        if len(items) == 1 and key not in existing:
            continue
        for source, target in items:
            conflicts.append(f"コピー元: {source} → 保存先: {target}")
        for path in existing.get(key, ()):
            conflicts.append(f"既存の同名項目: {path}")
    if conflicts:
        raise ImportConflictError("同名ファイルの衝突を検出しました。\n" + "\n".join(conflicts))


def copy_to_staging(source: Path, staged: Path) -> None:
    """今回専用の作業フォルダーでも、既存ファイルへの書き込みは許可しない。"""

    with source.open("rb") as reader, staged.open("xb") as writer:
        shutil.copyfileobj(reader, writer)
    shutil.copystat(source, staged)


def remove_import_stage(stage_dir: Path) -> None:
    """廃棄する一時コピーに引き継いだ Windows の読み取り専用属性だけを解除する。"""
    if os.name == "nt":
        for path in stage_dir.iterdir():
            info = path.lstat()
            if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                    and info.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY):
                path.chmod(stat.S_IWRITE)
    shutil.rmtree(stage_dir)


def publish_import_file(
    staged: Path,
    target: Path,
    *,
    on_retry: Callable[[str], None] | None = None,
) -> int:
    """Windows の共有違反だけを再試行し、保存に成功するまでの再試行回数を返す。"""

    target.parent.mkdir(parents=True, exist_ok=True)
    retries = 0
    while True:
        try:
            # 待機中に同名ファイルが作られても、保存先を置き換えない。
            if os.name == "nt":
                staged.rename(target)
            else:
                os.link(staged, target)
            break
        except OSError as error:
            if getattr(error, "winerror", None) != _SHARING_VIOLATION:
                raise
            if retries == len(_RETRY_DELAYS):
                raise ImportFileLockedError(staged, target, error) from error
            delay = _RETRY_DELAYS[retries]
            retries += 1
            if on_retry is not None:
                on_retry(
                    f"{staged.name} は使用中です（WinError 32）。"
                    f"{delay}秒後に再試行します（{retries}/{len(_RETRY_DELAYS)}）。"
                )
            time.sleep(delay)

    if os.name != "nt":
        staged.unlink()
    return retries
