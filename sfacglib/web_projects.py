import json
import re
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from shutil import rmtree
from typing import Iterator, Literal

from loguru import logger
from pydantic import BaseModel

from .config import WEB_PROJECT_CATALOG_FILE, WEB_PROJECT_STATE_FILE
from .models.catalog import NovelCatalog, NovelCatalogItem

Stage = Literal['download', 'ocr', 'correction', 'done', 'skipped']
FORMATS = ('txt', 'epub')
_BOOK = re.compile(r'[1-9][0-9]{0,11}')
_PROJECT = re.compile(r'[a-f0-9]{12}(?:-completed)?')


class DownloadDiagnostic(BaseModel):
    chapter_url: str
    response_url: str = ''
    status: int | None = None
    content_type: str = ''
    response_hint: str = ''
    note: str = ''
    has_image: bool = False


class ChapterStatus(BaseModel):
    stage: Stage
    error: str = ''
    diagnostic: DownloadDiagnostic | None = None


class RateLimitReport(BaseModel):
    observed_at: datetime
    message: str
    headers: dict[str, str]
    response_hint: str = ''
    chapter_sequence: int | None = None
    chapter_attempts: int | None = None


class ProjectState(BaseModel):
    folder: str
    options: dict
    chapters: dict[str, ChapterStatus]
    export_pending: bool = True
    rate_limit: RateLimitReport | None = None


def chapter_key(section: int, entry: NovelCatalogItem) -> str:
    return f'{section}:{entry.idx}'


def save_atomic(path: Path, content: str | bytes) -> None:
    temp = path.with_suffix(path.suffix + '.pending')
    try:
        if isinstance(content, bytes):
            temp.write_bytes(content)
        else:
            temp.write_text(content, encoding='utf-8')
        temp.replace(path)
    finally:
        with suppress(OSError):
            temp.unlink(missing_ok=True)


def project_path(output: Path, book: str, name: str) -> Path:
    if not _BOOK.fullmatch(book) or not _PROJECT.fullmatch(name):
        raise FileNotFoundError('找不到此项目。')
    root = output.resolve()
    path = root / book / name
    if path.resolve() != path or not path.is_dir():
        raise FileNotFoundError('找不到此项目。')
    return path


def project_exports(path: Path) -> dict[str, Path]:
    files = {}
    for fmt in FORMATS:
        for file in sorted(path.glob(f'*.{fmt}')):
            if file.is_file() and file.resolve() == file:
                files[fmt] = file
                break
    return files


@dataclass
class WebProject:
    path: Path
    catalog: NovelCatalog
    state: ProjectState
    legacy: bool = False

    @property
    def folder(self) -> Path:
        return self.path / self.state.folder

    def target(self, item: NovelCatalogItem) -> Path:
        path = self.folder / item.file
        if not path.resolve().is_relative_to(self.folder):
            raise ValueError('项目包含无效的章节路径。')
        return path

    @classmethod
    def create(cls, path: Path, folder: Path, catalog: NovelCatalog, options: dict):
        state = ProjectState(folder=folder.name, options=options, chapters={
            chapter_key(section.idx, item): ChapterStatus(
                stage='skipped' if item.is_gif and not options['include_purchased'] else 'download',
            ) for section in catalog.sections for item in section.items
        })
        project = cls(path, catalog, state)
        project.save_catalog()
        project.save()
        return project

    @classmethod
    def load(cls, path: Path):
        state_path = path / WEB_PROJECT_STATE_FILE
        if state_path.is_file():
            state = ProjectState.model_validate_json(state_path.read_bytes())
            folder = path / state.folder
            if folder.parent != path or folder.resolve() != folder or not folder.is_dir():
                raise ValueError('项目目录无效。')
            return cls(path, NovelCatalog.load(path / WEB_PROJECT_CATALOG_FILE), state)

        for catalog_file in sorted(path.glob('*/catalog.json')):
            if catalog_file.resolve() == catalog_file:
                return cls.load_legacy(path, catalog_file)
        raise FileNotFoundError('此项目没有可读取的章节目录。')

    @classmethod
    def load_legacy(cls, path: Path, catalog_file: Path):
        catalog = NovelCatalog.load(catalog_file)
        formats = list(project_exports(path))
        folder = catalog_file.parent
        items = [(chapter_key(section.idx, item), item) for section in catalog.sections for item in section.items]
        corrected = any(item.is_gif and (folder / item.file).with_suffix('.raw.txt').is_file() for _, item in items)
        state = ProjectState(folder=folder.name, options={
            'book': path.parent.name, 'formats': formats or ['txt'],
            'include_purchased': any(item.is_gif for _, item in items), 'correct_ocr': corrected,
        }, chapters={}, export_pending=False)
        project = cls(path, catalog, state, legacy=True)
        for key, item in items:
            if not item.file:
                continue
            target = project.target(item)
            if target.is_file() and target.stat().st_size:
                stage = 'done'
                if item.is_gif and corrected and not target.with_suffix('.raw.txt').is_file():
                    stage = 'correction'
            elif item.is_gif and target.with_suffix('.gif').is_file():
                stage = 'ocr'
            elif formats:
                stage = 'download'
            else:
                continue
            state.chapters[key] = ChapterStatus(stage=stage)
        return project

    def save_catalog(self) -> None:
        save_atomic(self.path / WEB_PROJECT_CATALOG_FILE, self.catalog.model_dump_json())

    def save(self) -> None:
        save_atomic(self.path / WEB_PROJECT_STATE_FILE, self.state.model_dump_json())

    def diagnostic_image(self, key: str) -> Path:
        if not re.fullmatch(r'[0-9]+:[0-9]+', key):
            raise ValueError('无效的章节编号。')
        return self.path / f'download-error-{key.replace(":", "-")}.png'

    @property
    def retry_export(self) -> bool:
        return self.state.export_pending and any(status.stage in ('done', 'correction')
                                                 for status in self.state.chapters.values())

    def update(self, key: str, stage: Stage, error: str = '', diagnostic: DownloadDiagnostic | None = None) -> None:
        self.state.chapters[key] = ChapterStatus(stage=stage, error=error, diagnostic=diagnostic)
        self.save()

    def pending(self) -> list[dict]:
        rows = []
        for section in self.catalog.sections:
            for item in section.items:
                key = chapter_key(section.idx, item)
                status = self.state.chapters.get(key)
                if status and status.stage not in ('done', 'skipped'):
                    rows.append({'key': key, 'title': item.title, 'sequence': item.sequence, **status.model_dump()})
        return rows


def _project_paths(output: Path) -> Iterator[Path]:
    for candidate in output.resolve().glob('*/*'):
        try:
            path = project_path(output, candidate.parent.name, candidate.name)
        except OSError:
            continue
        yield path


def list_projects(output: Path) -> list[dict]:
    projects = []
    for path in _project_paths(output):
        try:
            updated = path.stat().st_mtime
        except OSError:
            continue
        title, pending, retry_export = f'作品 #{path.parent.name}', 0, False
        with suppress(OSError, ValueError):
            project = WebProject.load(path)
            title = project.catalog.title
            pending = len(project.pending())
            retry_export = project.retry_export
        projects.append({'book': path.parent.name, 'id': path.name, 'title': title,
                         'updated': updated, 'pending': pending, 'retry_export': retry_export,
                         'formats': list(project_exports(path))})
    return sorted(projects, key=lambda item: item['updated'], reverse=True)


def delete_project(output: Path, book: str, name: str) -> None:
    rmtree(project_path(output, book, name))


def delete_all_projects(output: Path) -> tuple[set[tuple[str, str]], int]:
    deleted = set()
    failed = 0
    for path in _project_paths(output):
        try:
            rmtree(path)
        except OSError:
            logger.exception('删除下载项目失败 ({}/{})', path.parent.name, path.name)
            failed += 1
        else:
            deleted.add((path.parent.name, path.name))
    return deleted, failed
