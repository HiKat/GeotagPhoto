"""写真の取り込み時に同名ファイルの上書きを防ぐ。"""

import os
import shutil
from collections import defaultdict
from pathlib import Path


class ImportConflictError(FileExistsError):
    """コピー元と、衝突した保存先をまとめて報告する。"""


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


def publish_import_file(staged: Path, target: Path) -> None:
    """確認後に同名ファイルが作成された場合も、置き換えずに失敗する。"""

    target.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        # Windows の rename は保存先が存在すると FileExistsError になる。
        staged.rename(target)
    else:
        # POSIX の rename は既存ファイルを置換するので、新規リンクだけを許可する。
        os.link(staged, target)
        staged.unlink()
