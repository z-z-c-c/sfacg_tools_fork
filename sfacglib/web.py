import argparse
import asyncio
import json
import re
import webbrowser
from collections import deque
from concurrent.futures import FIRST_COMPLETED, CancelledError, Future, ThreadPoolExecutor, wait
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from io import BytesIO
from math import ceil
from pathlib import Path
from secrets import token_urlsafe
from threading import Event
from time import monotonic
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import requests
from aiohttp import web
from aiohttp.helpers import content_disposition_header
from bs4 import BeautifulSoup
from loguru import logger
from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI
from PIL import Image
from pydantic import BaseModel, Field, SecretStr, ValidationError
from urllib3.exceptions import InvalidHeader
from urllib3.util.retry import Retry

from .auth import Auth
from .base import AntiScrapingError, InvalidNovelError
from .config import (
    COOKIE_PATH,
    LLM_CORRECTION_AUTO_INITIAL_WORKERS,
    LLM_CORRECTION_AUTO_MAX_WORKERS,
    LLM_CORRECTION_MANUAL_DEFAULT_WORKERS,
    LLM_CORRECTION_MAX_WORKERS,
    LLM_TIMEOUT,
    PROJECT_DIR,
    WEB_CHAPTER_QUEUE_DEFAULT_SIZE,
    WEB_CHAPTER_QUEUE_MAX_SIZE,
    WEB_COOKIE_GUIDE_IMAGE,
    WEB_DOWNLOAD_DIAGNOSTIC_IMAGE_BYTES,
    WEB_DOWNLOAD_DIAGNOSTIC_IMAGE_PIXELS,
    WEB_DOWNLOAD_INTERVAL_DEFAULT,
    WEB_DOWNLOAD_INTERVAL_MAX,
    WEB_OCR_DEFAULT_WORKERS,
    WEB_OCR_MAX_WORKERS,
    WEB_RATE_LIMIT_BODY_LIMIT,
    WEB_RATE_LIMIT_HEADERS,
    WEB_RATE_LIMIT_HINT_LIMIT,
    WEB_SESSION_ROTATE_DEFAULT,
    WEB_SESSION_ROTATE_MAX,
    settings,
)
from .fetcher import Fetcher
from .models.catalog import NovelCatalogItem, NovelCatalogSection
from .novel import Novel, NovelChapter
from .ocr.chatbot import request_ocr_correction
from .ocr.engine import OCRDevice, select_ocr_backend
from .selectors import SelectorError, Selectors
from .utils.convert import author_chapter_number, convert
from .web_credentials import SUPPORTED as CREDENTIAL_STORAGE_SUPPORTED
from .web_credentials import WebCredentials
from .web_projects import (
    FORMATS, DownloadDiagnostic, RateLimitReport, Stage, WebProject, chapter_key, delete_all_projects, delete_project,
    list_projects, project_exports, project_path, save_atomic,
)

OUTPUT_DIR = PROJECT_DIR / 'output' / 'web'
PAGE = Path(__file__).with_name('web.html')
EDGE_PAIR = '/api/settings/edge/pair'
EDGE_IMPORT = '/api/settings/edge/import'
STOPPING_MESSAGE = '正在中断，等待已开始的操作结束。'
DownloadInterval = Annotated[float, Field(ge=0, le=WEB_DOWNLOAD_INTERVAL_MAX, strict=True)]
SessionRotateChapters = Annotated[int, Field(ge=0, le=WEB_SESSION_ROTATE_MAX, strict=True)]


class BookInput(BaseModel):
    book: str = Field(min_length=1, max_length=512)


class JobInput(BookInput):
    formats: list[str] = Field(min_length=1, max_length=2)
    start: int | None = Field(default=None, ge=1)
    end: int | None = Field(default=None, ge=1)
    download_interval: DownloadInterval = WEB_DOWNLOAD_INTERVAL_DEFAULT
    session_rotate_chapters: SessionRotateChapters = WEB_SESSION_ROTATE_DEFAULT
    include_purchased: bool = True
    ocr_device: OCRDevice = 'auto'
    ocr_workers: int = Field(default=WEB_OCR_DEFAULT_WORKERS, ge=1, le=WEB_OCR_MAX_WORKERS, strict=True)
    ocr_queue_limit: int = Field(default=WEB_CHAPTER_QUEUE_DEFAULT_SIZE, ge=1, le=WEB_CHAPTER_QUEUE_MAX_SIZE, strict=True)
    correct_ocr: bool = False
    correction_queue_limit: int = Field(
        default=WEB_CHAPTER_QUEUE_DEFAULT_SIZE, ge=1, le=WEB_CHAPTER_QUEUE_MAX_SIZE, strict=True,
    )
    correction_mode: Literal['auto', 'manual'] = 'manual'
    correction_workers: int = Field(
        default=LLM_CORRECTION_MANUAL_DEFAULT_WORKERS, ge=1, le=LLM_CORRECTION_MAX_WORKERS, strict=True,
    )


class CorrectionWindow:
    def __init__(self, options: JobInput):
        if options.correction_mode == 'manual':
            self.current = self.maximum = options.correction_workers
        else:
            self.current = LLM_CORRECTION_AUTO_INITIAL_WORKERS
            self.maximum = LLM_CORRECTION_AUTO_MAX_WORKERS
        self.successes = 0
        self.generation = 0

    def record(self, successes: int, failed: bool):
        if failed:
            self.current = self.current // 2 + 1
            self.successes = 0
            self.generation += 1
        elif self.current < self.maximum:
            self.successes += successes
            if self.successes >= self.current:
                self.current = min(self.current * 2, self.maximum)
                self.successes = 0
                self.generation += 1


class AccountInput(BaseModel):
    cookie: SecretStr = Field(default=SecretStr(''), max_length=12000)


class ProjectRetryInput(BaseModel):
    chapter: str | None = Field(default=None, pattern=r'^\d+:\d+$')
    download_interval: DownloadInterval | None = None
    session_rotate_chapters: SessionRotateChapters | None = None


class EdgeImport(AccountInput):
    ticket: str = Field(min_length=32, max_length=64)


class RememberInput(BaseModel):
    remember: bool = Field(strict=True)


class ModelInput(BaseModel):
    base_url: str = Field(max_length=512)
    model: str = Field(max_length=160)
    api_key: SecretStr = Field(max_length=2048)

    def connect(self, timeout: float) -> OpenAI:
        url = urlsplit(self.base_url.strip())
        is_local = url.hostname in ('localhost', '127.0.0.1', '::1')
        if url.scheme != 'https' and not (url.scheme == 'http' and is_local):
            raise ValueError('API 地址须使用 HTTPS，本机模型可使用 HTTP。')
        if not url.hostname or url.username or url.password or url.query or url.fragment:
            raise ValueError('请填写 API 基础地址，例如 https://api.openai.com/v1。')
        if not self.model.strip() or not self.api_key.get_secret_value().strip():
            raise ValueError('请填写模型名称和 API Key。本机免密服务可填写任意占位值。')
        return OpenAI(
            api_key=self.api_key.get_secret_value().strip(),
            base_url=self.base_url.strip(),
            timeout=timeout,
            max_retries=0,
            http_client=httpx.Client(
                timeout=timeout,
                follow_redirects=False,
                limits=httpx.Limits(max_connections=LLM_CORRECTION_MAX_WORKERS),
            ),
        )


def default_model() -> ModelInput | None:
    if settings.llm_api_key:
        return ModelInput(
            base_url=settings.llm_base_url or 'https://api.openai.com/v1',
            model=settings.llm_model or 'gpt-4o-mini',
            api_key=settings.llm_api_key,
        )
    if settings.chatbot_base_url and settings.chatbot_api_key and settings.chatbot_model:
        return ModelInput(
            base_url=settings.chatbot_base_url, model=settings.chatbot_model, api_key=settings.chatbot_api_key,
        )
    return None


def account_auth(cookie: str) -> Auth | None:
    if cookie or settings.cookie:
        return Auth.from_cookie_header(cookie or settings.cookie)
    auth = Auth()
    return auth if auth.load() else None


def check_account(cookie: str) -> str:
    auth = account_auth(cookie)
    with requests.Session() as session:
        if not auth or not auth.validate(session):
            raise ValueError('菠萝包登录验证失败，请检查 Cookie 是否有效及官网是否可访问。')
    return auth.username


def check_model(model: ModelInput):
    with model.connect(timeout=15) as client:
        request_ocr_correction(client, model.model.strip(), '今天的天汽很好。')


def model_error(exc: Exception) -> str:
    if isinstance(exc, APITimeoutError):
        return '模型请求超时，请检查服务是否可用。'
    if isinstance(exc, APIConnectionError):
        return '无法连接模型服务，请检查 API 地址和网络。'
    if isinstance(exc, APIStatusError):
        return {
            401: 'API Key 验证失败。',
            403: 'API Key 权限不足。',
            404: 'API 地址或模型名称有误。',
            429: '模型服务限流或额度不足。',
        }.get(exc.status_code, f'模型服务请求失败（HTTP {exc.status_code}）。')
    if isinstance(exc, ValueError):
        return str(exc)
    return '模型请求失败，请检查配置。'


def book_id(value: str) -> int:
    value = value.strip()
    match = re.fullmatch(r'[0-9]{1,12}', value)
    if match and int(value):
        return int(value)
    url = urlsplit(value)
    match = re.fullmatch(r'/(?:novel|b)/([0-9]{1,12})(?:/mainindex)?/?', url.path, re.IGNORECASE)
    if url.scheme in ('https', 'http') and url.netloc.lower() in ('book.sfacg.com', 'm.sfacg.com'):
        if match and int(match[1]):
            return int(match[1])
    raise ValueError('请输入菠萝包作品页链接或数字书籍 ID。')


def preview_chapter_catalog(nid: int) -> dict:
    fetcher = Fetcher.no_auth(max_retries=1)
    try:
        sections = Novel.read_chapter_catalog(nid, fetcher, Selectors())
    finally:
        fetcher.public_session.close()
        fetcher.auth_session.close()

    return {
        'book_id': nid,
        'sections': [
            {
                'title': section.title,
                'chapters': [
                    {
                        'sequence': item.sequence,
                        'author_number': author_chapter_number(item.title),
                        'title': item.title,
                    }
                    for item in section.items
                ],
            }
            for section in sections
        ],
        'total': sum(len(section.items) for section in sections),
    }


def correct_chapter_text(
    client: OpenAI, model: str, target: Path, text: str, stopped: Event,
) -> str | None:
    if stopped.is_set():
        raise CancelledError()
    try:
        revised = request_ocr_correction(client, model, text)
    except Exception as exc:
        return model_error(exc)
    try:
        save_atomic(target.with_suffix('.raw.txt'), text)
        save_atomic(target, revised)
    except OSError:
        return '无法写入纠错结果，请检查输出目录。'
    return None


def response_hint(response: requests.Response) -> str:
    media_type = response.headers.get('Content-Type', '').partition(';')[0].strip().lower()
    if media_type not in ('text/html', 'application/xhtml+xml', 'text/plain', 'application/json', 'application/problem+json'):
        return ''
    body = (response.content or b'')[:WEB_RATE_LIMIT_BODY_LIMIT]
    if media_type in ('text/html', 'application/xhtml+xml'):
        page = BeautifulSoup(body, 'html.parser')
        for node in page.select('script, style, template, form, noscript'):
            node.extract()
        hint = page.get_text(' ', strip=True)
    elif media_type in ('application/json', 'application/problem+json'):
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            return ''
        if isinstance(payload, dict):
            error = payload.get('error')
            fields = ('message', 'detail', 'description', 'reason', 'title', 'error')
            parts = [value for source in (payload, error) if isinstance(source, dict)
                     for field in fields if isinstance(value := source.get(field), str)]
            hint = ' '.join(dict.fromkeys(parts))
        else:
            hint = payload if isinstance(payload, str) else ''
    else:
        try:
            hint = body.decode(response.encoding or 'utf-8', errors='replace')
        except LookupError:
            hint = body.decode('utf-8', errors='replace')
    hint = re.sub(r'https?://[^\s<>]+', '[链接]', hint)
    hint = re.sub(r'(?i)\b(cookie|authorization|token|api[_-]?key)\s*[:=]\s*[^\r\n]+', r'\1: [已隐藏]', hint)
    return ' '.join(hint.split())[:WEB_RATE_LIMIT_HINT_LIMIT]


def rate_limit_report(exc: BaseException | None, *, chapter_sequence: int | None = None,
                      chapter_attempts: int | None = None) -> RateLimitReport | None:
    if not isinstance(exc, requests.HTTPError) or exc.response is None or exc.response.status_code != 429:
        return None
    response = exc.response
    message = '菠萝包限流（HTTP 429），已停止请求新章节。'
    seconds = 0
    retry_after = response.headers.get('Retry-After')
    if retry_after:
        with suppress(InvalidHeader, OverflowError, ValueError):
            seconds = ceil(Retry().parse_retry_after(retry_after))
    message += f'请至少等待 {seconds} 秒后重试。' if seconds > 0 else '请稍后重试。'
    return RateLimitReport(
        observed_at=datetime.now(UTC), message=message, response_hint=response_hint(response),
        headers={key: ' '.join(value.split())[:WEB_RATE_LIMIT_HINT_LIMIT] for key in WEB_RATE_LIMIT_HEADERS
                 if (value := response.headers.get(key))},
        chapter_sequence=chapter_sequence, chapter_attempts=chapter_attempts,
    )


class ChapterResponseFetcher(Fetcher):
    last_response: requests.Response | None = None

    def get(self, *args, **kwargs) -> requests.Response:
        try:
            response = super().get(*args, **kwargs)
        except requests.HTTPError as exc:
            self.last_response = exc.response
            raise
        self.last_response = response
        return response


@dataclass(frozen=True)
class ChapterWork:
    section_id: int
    entry: NovelCatalogItem
    chapter: NovelChapter
    target: Path

    @property
    def key(self) -> str:
        return chapter_key(self.section_id, self.entry)

    def download(self) -> None:
        self.target.parent.mkdir(parents=True, exist_ok=True)
        staging = self.target.with_suffix('.downloading.md')
        suffix = '.gif' if self.entry.is_gif else '.md'
        downloaded = staging.with_suffix(suffix)
        try:
            downloaded.unlink(missing_ok=True)
            self.chapter.download(staging)
            if not downloaded.is_file() or not downloaded.stat().st_size:
                raise ValueError('章节图片或正文为空')
            downloaded.replace(self.target.with_suffix(suffix))
        finally:
            with suppress(OSError):
                downloaded.unlink(missing_ok=True)

    def recognize(self, device: OCRDevice) -> str:
        from .ocr import ocr_image

        text = ocr_image(self.target.with_suffix('.gif'), device=device).strip()
        if not text:
            raise ValueError('图片未识别到文字')
        save_atomic(self.target, text)
        return text


def download_diagnostic(work: ChapterWork, project: WebProject, response: requests.Response | None) -> DownloadDiagnostic:
    diagnostic = DownloadDiagnostic(chapter_url=work.chapter.url)
    if not work.chapter.is_vip and not work.entry.chapter_url and not work.chapter.vol_id:
        diagnostic.note = '目录缺少卷 ID，生成的章节链接也缺少卷号。'
    if response is None:
        return diagnostic

    with suppress(ValueError):
        url = urlsplit(response.url or '')
        if url.scheme in ('http', 'https') and url.hostname:
            diagnostic.response_url = f'{url.scheme}://{url.hostname}{url.path}'
    diagnostic.status = response.status_code
    diagnostic.content_type = response.headers.get('Content-Type', '')[:160]
    diagnostic.response_hint = response_hint(response)
    content = response.content or b''
    if work.entry.is_gif and 0 < len(content) <= WEB_DOWNLOAD_DIAGNOSTIC_IMAGE_BYTES:
        try:
            with Image.open(BytesIO(content), formats=['PNG', 'JPEG', 'WEBP']) as image:
                if image.width * image.height <= WEB_DOWNLOAD_DIAGNOSTIC_IMAGE_PIXELS:
                    preview = BytesIO()
                    image.convert('RGBA').save(preview, format='PNG')
                    save_atomic(project.diagnostic_image(work.key), preview.getvalue())
                    diagnostic.has_image = True
        except (OSError, ValueError, Image.DecompressionBombError):
            pass
    return diagnostic


def refresh_chapter_sources(nid: int, project: WebProject, fetcher: Fetcher, selectors: Selectors,
                            legacy_entries: list[NovelCatalogItem]) -> None:
    sections = Novel.read_chapter_catalog(nid, fetcher, selectors)
    by_id = {item.chapter_id: item for section in sections for item in section.items if item.chapter_id}
    for entry in legacy_entries:
        updated = by_id.get(entry.chapter_id)
        if updated is not None:
            entry.chapter_url = updated.chapter_url
            entry.is_vip = updated.is_vip
            entry.is_gif = updated.is_gif
    project.save_catalog()


def download_book(
    nid: int, options: JobInput, output: Path, progress, stopped: Event, cookie: str = '',
    model: ModelInput | None = None, *, project: WebProject | None = None, retry_key: str | None = None,
) -> dict[str, Path]:
    fetcher = ChapterResponseFetcher.no_auth(stop_event=stopped)
    client = None
    correction_pool = None
    window = CorrectionWindow(options)
    try:
        fetcher.check_stopped()
        retrying = project is not None
        output = output.resolve()
        if project is None:
            progress(phase='正在读取作品目录')
            novel = Novel(nid, output_dir=output, fetcher=fetcher)
            catalog = novel._load_catalog()
            entries = [(section.idx, item.idx) for section in catalog.sections for item in section.items]
            start = options.start or 1
            end = min(options.end or len(entries), len(entries))
            if start > end:
                raise ValueError(f'这个范围没有章节。目录共 {len(entries)} 章。')
            selected = set(entries[start - 1:end])
            for section in catalog.sections:
                section.items = [item for item in section.items if (section.idx, item.idx) in selected]
            catalog.sections = [section for section in catalog.sections if section.items]
            project = WebProject.create(output, novel.dir_path, catalog, options.model_dump())
        elif project.legacy:
            project.save_catalog()
            project.save()

        fetcher.check_stopped()
        selectors = Selectors()
        pending: list[tuple[NovelCatalogSection, NovelCatalogItem, Path, Stage]] = []
        for section in project.catalog.sections:
            for entry in section.items:
                key = chapter_key(section.idx, entry)
                status = project.state.chapters.get(key)
                if not status or status.stage == 'done' or (retrying and status.stage == 'skipped'):
                    continue
                if retry_key and key != retry_key:
                    continue
                stage = status.stage
                target = project.target(entry)
                raw = target.with_suffix('.raw.txt')
                gif = target.with_suffix('.gif')
                if stage == 'correction' and not any(path.is_file() and path.stat().st_size for path in (target, raw)):
                    stage = 'ocr'
                if stage == 'ocr' and not (gif.is_file() and gif.stat().st_size):
                    stage = 'download'
                pending.append((section, entry, target, stage))

        if retrying:
            legacy_entries = [entry for _, entry, _, stage in pending
                              if stage == 'download' and entry.is_vip is None and entry.chapter_id]
            if legacy_entries:
                progress(phase='正在更新待重试章节的官网链接')
                refresh_chapter_sources(nid, project, fetcher, selectors, legacy_entries)
                fetcher.check_stopped()

        requested: deque[tuple[ChapterWork, Stage]] = deque()
        for section, entry, target, stage in pending:
            chapter = NovelChapter.from_catalog(entry, section, str(nid), fetcher, selectors)
            work = ChapterWork(section.idx, entry, chapter, target)
            if stage == 'download' and entry.is_gif and not options.include_purchased:
                stage = 'skipped'
            if stage != project.state.chapters[work.key].stage:
                project.update(work.key, stage)
            requested.append((work, stage))

        needs_gif_download = any(work.entry.is_gif and stage == 'download' for work, stage in requested)
        needs_vip_download = any(work.chapter.is_vip and stage == 'download' for work, stage in requested)
        needs_ocr = needs_gif_download or any(stage == 'ocr' for _, stage in requested)
        needs_correction = any(stage == 'correction' for _, stage in requested) or (options.correct_ocr and needs_ocr)
        if needs_vip_download:
            progress(phase='正在验证菠萝包登录状态')
            auth = account_auth(cookie)
            authenticated = auth and auth.validate(fetcher.auth_session)
            fetcher.check_stopped()
            if not authenticated:
                raise ValueError('菠萝包登录已失效或尚未配置。请在账号设置中验证 Cookie。')
            auth.apply(fetcher.auth_session)
        if needs_correction:
            if model is None:
                raise ValueError('请先配置并测试纠错模型。')
            client = model.connect(timeout=LLM_TIMEOUT)
            correction_pool = ThreadPoolExecutor(max_workers=window.maximum)
            progress(correction_concurrency=window.current, correction_limit=window.maximum)

        ocr_device = options.ocr_device
        if needs_ocr:
            progress(phase='正在初始化 OCR')
            ocr_device = select_ocr_backend(ocr_device)
            progress(ocr_backend=ocr_device)
        project.state.export_pending = True
        project.state.options['download_interval'] = options.download_interval
        project.state.options['session_rotate_chapters'] = options.session_rotate_chapters
        project.save()
        progress(title=project.catalog.title, total=len(requested))
        saved: set[str] = set()
        skipped = failed = corrected = correction_failed = 0
        ocr_queue: deque[ChapterWork] = deque()
        correction_queue: deque[tuple[ChapterWork, str]] = deque()
        corrections: dict[Future[str | None], tuple[ChapterWork, int]] = {}
        downloading: tuple[ChapterWork, Future[None]] | None = None
        next_download_at = 0.0
        chapter_attempts = 0
        session_downloads = 0
        session_rotations = 0
        recognizing: dict[Future[str], ChapterWork] = {}

        def record_chapter_failure(work: ChapterWork, stage: Stage, exc: Exception,
                                   diagnostic: DownloadDiagnostic | None = None):
            nonlocal failed
            project.update(work.key, stage, str(exc).split('\n', 1)[0][:240] or type(exc).__name__, diagnostic)
            if isinstance(exc, AntiScrapingError):
                raise exc
            failed += 1
            logger.warning(f'章节失败 ({nid}/{work.entry.chapter_id}): {exc}')

        def collect_corrections(completed: set[Future[str | None]]):
            nonlocal corrected, correction_failed
            if not completed:
                return
            successes = 0
            batch_failed = False
            for future in completed:
                work, generation = corrections.pop(future)
                try:
                    error = future.result()
                except CancelledError:
                    continue
                if error:
                    project.update(work.key, 'correction', error)
                    correction_failed += 1
                    batch_failed = True
                    progress(correction_error=error)
                else:
                    project.update(work.key, 'done')
                    corrected += 1
                    if generation == window.generation:
                        successes += 1
            window.record(successes, batch_failed)
            progress(
                corrected=corrected, correction_failed=correction_failed,
                correction_concurrency=window.current,
            )

        def dispatch_corrections():
            if correction_pool and client and model:
                while correction_queue and len(corrections) < window.current and not stopped.is_set():
                    work, text = correction_queue.popleft()
                    future = correction_pool.submit(
                        correct_chapter_text, client, model.model.strip(), work.target, text, stopped,
                    )
                    corrections[future] = (work, window.generation)

        def dispatch_ocr(pool: ThreadPoolExecutor):
            while (ocr_queue and len(recognizing) < options.ocr_workers
                   and len(correction_queue) < options.correction_queue_limit and not stopped.is_set()):
                work = ocr_queue.popleft()
                recognizing[pool.submit(work.recognize, ocr_device)] = work

        with (
            ThreadPoolExecutor(max_workers=1) as download_pool,
            ThreadPoolExecutor(max_workers=options.ocr_workers) as ocr_pool,
        ):
            while True:
                collect_corrections({future for future in corrections if future.done()})
                if downloading and downloading[1].done():
                    work, downloaded = downloading
                    downloading = None
                    response, fetcher.last_response = fetcher.last_response, None
                    next_download_at = monotonic() + options.download_interval
                    try:
                        downloaded.result()
                    except CancelledError:
                        pass
                    except Exception as exc:
                        if report := rate_limit_report(exc, chapter_sequence=work.entry.sequence,
                                                       chapter_attempts=chapter_attempts):
                            stopped.set()
                            project.state.rate_limit = report
                            progress(status='stopping', stop_reason=report.message, rate_limit=report.model_dump(mode='json'))
                            exc = ValueError(report.message)
                        diagnostic = download_diagnostic(work, project, response)
                        record_chapter_failure(work, 'download', exc, diagnostic)
                    else:
                        if project.state.chapters[work.key].diagnostic:
                            with suppress(OSError):
                                project.diagnostic_image(work.key).unlink(missing_ok=True)
                        session_downloads += 1
                        if work.entry.is_gif:
                            project.update(work.key, 'ocr')
                            ocr_queue.append(work)
                        else:
                            project.update(work.key, 'done')
                            saved.add(work.key)

                dispatch_corrections()
                blocked_ocr: set[Future[str]] = set()
                for recognized, work in tuple(recognizing.items()):
                    if not recognized.done():
                        continue
                    if (options.correct_ocr and len(correction_queue) >= options.correction_queue_limit
                            and not stopped.is_set()):
                        blocked_ocr.add(recognized)
                        continue
                    del recognizing[recognized]
                    try:
                        text = recognized.result()
                    except Exception as exc:
                        record_chapter_failure(work, 'ocr', exc)
                    else:
                        saved.add(work.key)
                        if options.correct_ocr:
                            project.update(work.key, 'correction')
                            if not stopped.is_set():
                                correction_queue.append((work, text))
                                dispatch_corrections()
                        else:
                            project.update(work.key, 'done')

                dispatch_ocr(ocr_pool)
                waiting_for_download = False
                while requested and not stopped.is_set():
                    work, stage = requested[0]
                    if stage == 'skipped':
                        skipped += 1
                    elif stage == 'correction':
                        if len(correction_queue) >= options.correction_queue_limit:
                            break
                        raw = work.target.with_suffix('.raw.txt')
                        try:
                            text = (raw if raw.is_file() and raw.stat().st_size else work.target).read_text(encoding='utf-8')
                            if not work.target.is_file() or not work.target.stat().st_size:
                                save_atomic(work.target, text)
                        except (OSError, UnicodeError) as exc:
                            record_chapter_failure(work, 'correction', exc)
                        else:
                            saved.add(work.key)
                            correction_queue.append((work, text))
                            dispatch_corrections()
                    elif stage == 'ocr':
                        reserved = int(downloading is not None and downloading[0].entry.is_gif)
                        if len(ocr_queue) + reserved >= options.ocr_queue_limit:
                            break
                        ocr_queue.append(work)
                        dispatch_ocr(ocr_pool)
                    else:
                        if downloading or (work.entry.is_gif and len(ocr_queue) >= options.ocr_queue_limit):
                            break
                        if monotonic() < next_download_at:
                            waiting_for_download = True
                            break
                        if options.session_rotate_chapters and session_downloads >= options.session_rotate_chapters:
                            fetcher.rotate_sessions()
                            session_downloads = 0
                            session_rotations += 1
                        fetcher.last_response = None
                        downloading = (work, download_pool.submit(work.download))
                        chapter_attempts += 1
                    requested.popleft()

                ocr_chapters = [work.entry.title for future, work in recognizing.items() if future not in blocked_ocr]
                progress(
                    phase='等待章节下载间隔' if waiting_for_download else '正在处理章节',
                    chapter=downloading[0].entry.title if downloading else '',
                    ocr_chapter=ocr_chapters[0] if ocr_chapters else '', ocr_chapters=ocr_chapters,
                    ocr_waiting=len(blocked_ocr), ocr_queued=len(ocr_queue), correction_queued=len(correction_queue),
                    correction_pending=len(corrections), done=len(saved) + skipped + failed,
                    saved=len(saved), skipped=skipped, failed=failed,
                    session_rotations=session_rotations,
                )
                active: list[Future] = list(corrections)
                if downloading:
                    active.append(downloading[1])
                active.extend(future for future in recognizing if future not in blocked_ocr)
                if stopped.is_set():
                    active.extend(blocked_ocr)
                if active:
                    delay = max(0, next_download_at - monotonic()) if waiting_for_download else 0.25
                    wait(active, timeout=min(0.25, delay), return_when=FIRST_COMPLETED)
                elif waiting_for_download:
                    stopped.wait(max(0, next_download_at - monotonic()))
                else:
                    break

        if stopped.is_set():
            return {}
        catalog = project.catalog.model_copy(deep=True)
        for section in catalog.sections:
            section.items = [item for item in section.items
                             if (status := project.state.chapters.get(chapter_key(section.idx, item)))
                             and status.stage in ('done', 'correction') and project.target(item).is_file()]
        catalog.sections = [section for section in catalog.sections if section.items]
        if not catalog.sections:
            raise ValueError('没有可导出的章节。可在「项目管理」查看失败原因和重试。')
        save_atomic(project.folder / 'catalog.json', catalog.model_dump_json())
        progress(phase='正在导出文件', chapter='')
        previous = project_exports(project.path)
        results = convert(project.folder, formats=options.formats, fetcher=fetcher)
        fetcher.check_stopped()
        files = {fmt: path for fmt, path in results.items() if path and path.is_file()}
        if set(files) != set(options.formats):
            raise ValueError('部分导出文件生成失败，可在「项目管理」重新导出。')
        for fmt, path in files.items():
            if fmt in previous and previous[fmt] != path:
                files[fmt] = path.replace(previous[fmt])
        project.state.export_pending = False
        project.save()
        return files
    finally:
        if correction_pool:
            correction_pool.shutdown(wait=True, cancel_futures=True)
        if client:
            client.close()
        fetcher.public_session.close()
        fetcher.auth_session.close()


@web.middleware
async def local_requests(request: web.Request, handler):
    if request.host.split(':', 1)[0] != '127.0.0.1':
        return web.json_response({'error': '请通过本机地址打开页面。'}, status=403)
    if request.method == 'POST':
        origin = request.headers.get('Origin', '')
        if request.path in (EDGE_PAIR, EDGE_IMPORT):
            if not re.fullmatch(r'chrome-extension://[a-p]{32}', origin):
                return web.json_response({'error': '请通过 Edge 扩展导入登录。'}, status=403)
        elif origin != f'http://{request.host}':
            return web.json_response({'error': '请从本机页面提交任务。'}, status=403)
    response = await handler(request)
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Content-Security-Policy'] = (
        "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "connect-src 'self'; img-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
    )
    return response


def create_app(output_dir: Path = OUTPUT_DIR, *, credentials: WebCredentials | None = None) -> web.Application:
    app = web.Application(client_max_size=16384, middlewares=[local_requests])
    state = {}
    files: dict[str, Path] = {}
    stopped = Event()
    task: asyncio.Task | None = None
    credentials = credentials if credentials is not None else WebCredentials()
    account_data = credentials.load('account')
    model_data = credentials.load('model')
    saved_cookie = account_data.get('cookie')
    current_cookie = saved_cookie if isinstance(saved_cookie, str) else ''
    current_model = None
    if model_data:
        with suppress(ValidationError):
            current_model = ModelInput.model_validate(model_data)
    remembering = {'account': bool(current_cookie), 'model': current_model is not None}
    account_state = '已恢复登录，下载时会重新验证' if current_cookie else ''
    account_revision = 0
    model_state = f'已恢复模型 · {current_model.model}' if current_model else ''
    config_lock = asyncio.Lock()
    catalog_lock = asyncio.Lock()
    projects_lock = asyncio.Lock()
    edge_tickets: dict[str, tuple[str, float]] = {}

    async def run_job(nid: int, options: JobInput, cookie: str, model: ModelInput | None,
                      project: WebProject | None, retry_key: str | None):
        loop = asyncio.get_running_loop()

        def apply_progress(updates: dict):
            if stopped.is_set():
                updates['phase'] = STOPPING_MESSAGE
            state.update(updates)

        def progress(**updates):
            loop.call_soon_threadsafe(apply_progress, updates)

        def stop_for_rate_limit(report: RateLimitReport):
            stopped.set()
            state.update(stop_reason=report.message, rate_limit=report.model_dump(mode='json'))
            logger.warning('HTTP 429: {}', report.model_dump_json())

        try:
            job_dir = output_dir / str(nid) / state['id']
            result = await asyncio.to_thread(download_book, nid, options, job_dir, progress, stopped, cookie, model,
                                             project=project, retry_key=retry_key)
            if stopped.is_set():
                return
            files.update(result)
            if not files:
                raise ValueError('没有生成导出文件。')
            state.update(status='done', phase='已导出', formats=list(files), chapter='')
        except InvalidNovelError as exc:
            cause = exc.__cause__
            if report := rate_limit_report(cause):
                stop_for_rate_limit(report)
                return
            elif isinstance(cause, InvalidNovelError):
                message = str(cause)
            elif isinstance(cause, SelectorError) and cause.page == 'novel_pc_index':
                message = '已读取作品信息，但无法解析章节目录。请确认官网目录页可正常打开。'
            else:
                message = '读取作品失败，请检查链接和菠萝包网页是否可访问。'
            state.update(status='error', phase=message)
        except CancelledError:
            stopped.set()
        except AntiScrapingError:
            state.update(status='error', phase='站点暂时限制访问，任务已停止。')
        except ValueError as exc:
            state.update(status='error', phase=str(exc))
        except Exception as exc:
            if report := rate_limit_report(exc):
                stop_for_rate_limit(report)
            else:
                logger.exception('网页下载任务失败')
                state.update(status='error', phase='下载或导出失败，详细信息见启动窗口。')
        finally:
            if stopped.is_set():
                state.update(status='stopped', phase=state.get('stop_reason') or '任务已中断，已有进度已保留。',
                             chapter='', ocr_chapter='', ocr_chapters=[], ocr_queued=0, ocr_waiting=0,
                             correction_queued=0, correction_pending=0)

    async def chapter_catalog(request: web.Request):
        if request.content_type != 'application/json':
            return web.json_response({'error': '请求格式应为 JSON。'}, status=415)
        try:
            options = BookInput.model_validate(await request.json())
            nid = book_id(options.book)
        except (ValidationError, TypeError):
            return web.json_response({'error': '请填写作品链接或书籍 ID。'}, status=400)
        except ValueError as exc:
            return web.json_response({'error': str(exc)}, status=400)
        if catalog_lock.locked():
            return web.json_response({'error': '正在读取另一个目录，请稍后重试。'}, status=409)
        async with catalog_lock:
            try:
                result = await asyncio.to_thread(preview_chapter_catalog, nid)
            except InvalidNovelError:
                return web.json_response({'error': '作品目录没有可读取的章节。'}, status=422)
            except SelectorError:
                return web.json_response({'error': '无法识别作品目录，请确认官网目录页可以打开。'}, status=502)
            except requests.RequestException:
                return web.json_response({'error': '无法访问作品目录，请核对链接或稍后重试。'}, status=502)
        return web.json_response(result)

    async def start_job(request: web.Request):
        if request.content_type != 'application/json':
            return web.json_response({'error': '请求格式应为 JSON。'}, status=415)
        try:
            options = JobInput.model_validate(await request.json())
            nid = book_id(options.book)
            if not set(options.formats) <= set(FORMATS):
                raise ValueError('请选择 TXT 或 EPUB。')
            if options.start and options.end and options.start > options.end:
                raise ValueError('起始章不能大于结束章。')
            model = None
            if options.correct_ocr:
                if not options.include_purchased:
                    raise ValueError('请先开启已购图片章节识别。')
                model = current_model or default_model()
                if model is None:
                    raise ValueError('请先配置并测试纠错模型。')
            options.formats = list(dict.fromkeys(options.formats))
        except ValidationError as exc:
            if any(issue['loc'][0] == 'session_rotate_chapters' for issue in exc.errors()):
                return web.json_response({
                    'error': f'更换会话章数须为 0 至 {WEB_SESSION_ROTATE_MAX} 的整数，0 表示关闭。'
                }, status=400)
            if any(issue['loc'][0] == 'download_interval' for issue in exc.errors()):
                return web.json_response({
                    'error': f'章节下载间隔须为 0 至 {WEB_DOWNLOAD_INTERVAL_MAX:g} 秒。'
                }, status=400)
            if any(issue['loc'][0] == 'ocr_device' for issue in exc.errors()):
                return web.json_response({'error': '请选择自动、CPU 或 GPU 识图。'}, status=400)
            if any(issue['loc'][0] == 'ocr_workers' for issue in exc.errors()):
                return web.json_response({'error': f'识图并发须为 1 至 {WEB_OCR_MAX_WORKERS} 的整数。'}, status=400)
            if any(issue['loc'][0] in ('ocr_queue_limit', 'correction_queue_limit') for issue in exc.errors()):
                return web.json_response({'error': f'队列上限须为 1 至 {WEB_CHAPTER_QUEUE_MAX_SIZE} 的整数。'}, status=400)
            if any(issue['loc'][0] in ('correction_mode', 'correction_workers') for issue in exc.errors()):
                return web.json_response({'error': '请选择并发模式，手动并发须为 1 至 256 的整数。'}, status=400)
            return web.json_response({'error': '请填写作品链接、导出格式和有效的章节范围。'}, status=400)
        except TypeError:
            return web.json_response({'error': '请填写作品链接、导出格式和有效的章节范围。'}, status=400)
        except ValueError as exc:
            return web.json_response({'error': str(exc)}, status=400)
        if projects_lock.locked() or (task and not task.done()):
            return web.json_response({'error': '已有任务正在运行。'}, status=409)
        launch_job(nid, uuid4().hex[:12], options, model)
        return web.json_response(state, status=202)

    def launch_job(nid: int, name: str, options: JobInput, model: ModelInput | None,
                   project: WebProject | None = None, retry_key: str | None = None):
        nonlocal task
        stopped.clear()
        state.clear()
        state.update(
            id=name, run=uuid4().hex, book=str(nid), status='running', phase='正在准备',
            title=project.catalog.title if project else f'作品 #{nid}',
            done=0, total=0, saved=0, skipped=0, failed=0, corrected=0, correction_failed=0,
            ocr_chapter='', ocr_chapters=[], ocr_backend='', ocr_queued=0, ocr_waiting=0,
            ocr_limit=options.ocr_workers, ocr_queue_limit=options.ocr_queue_limit,
            correction_queue_limit=options.correction_queue_limit, correction_queued=0, correction_pending=0,
            correction_concurrency=0, correction_limit=0, session_rotations=0, formats=[],
        )
        files.clear()
        task = asyncio.create_task(run_job(nid, options, current_cookie, model, project, retry_key))

    async def stop_job(request: web.Request):
        if not task or task.done() or request.match_info['run'] != state.get('run'):
            return web.json_response({'error': '当前任务已结束或已切换。'}, status=409)
        stopped.set()
        state.update(status='stopping', phase=STOPPING_MESSAGE)
        return web.json_response(state, status=202)

    async def projects_index(_):
        return web.json_response(await asyncio.to_thread(list_projects, output_dir))

    async def project_details(request: web.Request):
        try:
            path = project_path(output_dir, request.match_info['book'], request.match_info['project'])
            project = await asyncio.to_thread(WebProject.load, path)
            return web.json_response({'chapters': project.pending(), 'legacy': project.legacy,
                                      'retry_export': project.retry_export,
                                      'rate_limit': project.state.rate_limit.model_dump(mode='json')
                                      if project.state.rate_limit else None})
        except (OSError, ValueError):
            return web.json_response({'error': '此项目没有可读取的章节记录。'}, status=404)

    async def retry_project(request: web.Request):
        if request.content_type != 'application/json':
            return web.json_response({'error': '请求格式应为 JSON。'}, status=415)
        try:
            retry = ProjectRetryInput.model_validate(await request.json())
        except ValidationError as exc:
            if any(issue['loc'][0] == 'session_rotate_chapters' for issue in exc.errors()):
                return web.json_response({
                    'error': f'更换会话章数须为 0 至 {WEB_SESSION_ROTATE_MAX} 的整数，0 表示关闭。'
                }, status=400)
            if any(issue['loc'][0] == 'download_interval' for issue in exc.errors()):
                return web.json_response({
                    'error': f'章节下载间隔须为 0 至 {WEB_DOWNLOAD_INTERVAL_MAX:g} 秒。'
                }, status=400)
            return web.json_response({'error': '请选择要重试的章节。'}, status=400)
        except (TypeError, ValueError):
            return web.json_response({'error': '请选择要重试的章节。'}, status=400)
        if projects_lock.locked() or (task and not task.done()):
            return web.json_response({'error': '请等当前任务结束后再重试。'}, status=409)
        async with projects_lock:
            book, name = request.match_info['book'], request.match_info['project']
            try:
                path = project_path(output_dir, book, name)
                project = await asyncio.to_thread(WebProject.load, path)
                options = JobInput.model_validate(project.state.options)
                if retry.download_interval is not None:
                    options.download_interval = retry.download_interval
                if retry.session_rotate_chapters is not None:
                    options.session_rotate_chapters = retry.session_rotate_chapters
                if not set(options.formats) <= set(FORMATS):
                    raise ValueError('不支持的导出格式')
            except (OSError, ValueError):
                return web.json_response({'error': '找不到可重试的项目记录。'}, status=404)
            pending = project.pending()
            if retry.chapter:
                pending = [row for row in pending if row['key'] == retry.chapter]
            if not pending and (retry.chapter or not project.retry_export):
                return web.json_response({'error': '此项目没有选中的未完成内容。'}, status=400)
            launch_job(int(book), name, options, current_model or default_model(), project, retry.chapter)
        return web.json_response(state, status=202)

    async def remove_project(request: web.Request):
        if projects_lock.locked() or (task and not task.done()):
            return web.json_response({'error': '请等当前任务结束后再删除项目。'}, status=409)
        async with projects_lock:
            book, name = request.match_info['book'], request.match_info['project']
            try:
                await asyncio.to_thread(delete_project, output_dir, book, name)
            except FileNotFoundError:
                return web.json_response({'error': '找不到此项目。'}, status=404)
            except OSError:
                logger.exception('删除下载项目失败')
                return web.json_response({'error': '项目删除未完成，请检查文件是否正被其他程序使用。'}, status=500)
            if state.get('book') == book and state.get('id') == name:
                state.clear()
                files.clear()
        return web.json_response({'message': '项目已删除。'})

    async def remove_all_projects(_):
        if projects_lock.locked() or (task and not task.done()):
            return web.json_response({'error': '请等当前任务结束后再删除项目。'}, status=409)
        async with projects_lock:
            deleted, failed = await asyncio.to_thread(delete_all_projects, output_dir)
            if (state.get('book'), state.get('id')) in deleted:
                state.clear()
                files.clear()
        message = f'已删除 {len(deleted)} 个项目。'
        if failed:
            message += f'另有 {failed} 个项目未能删除，请关闭可能正在使用这些文件的程序后重试。'
        return web.json_response({'message': message, 'failed': failed})

    async def config_status(_):
        return web.json_response({
            'account': account_state or ('检测到本机配置，可验证登录' if settings.cookie or COOKIE_PATH.is_file() else '未验证'),
            'account_revision': account_revision,
            'model': model_state or ('检测到本机配置，可测试连接' if default_model() else '未配置'),
            'credential_storage': CREDENTIAL_STORAGE_SUPPORTED,
            'remembering': remembering,
            'has_cookie': bool(current_cookie) or bool(settings.cookie) or COOKIE_PATH.is_file(),
            'has_model_key': bool(current_model or default_model()),
            'model_config': (
                {'base_url': current_model.base_url, 'model': current_model.model} if current_model else None
            ),
        })

    async def save_credential(kind: str, remember: bool):
        data = None
        if remember and kind == 'account' and current_cookie:
            data = {'cookie': current_cookie}
        if remember and kind == 'model' and current_model:
            data = {
                'base_url': current_model.base_url,
                'model': current_model.model,
                'api_key': current_model.api_key.get_secret_value(),
            }
        await asyncio.to_thread(credentials.save, kind, data)

    async def persist_verified(kind: str) -> str:
        if remembering[kind]:
            try:
                await save_credential(kind, True)
            except OSError:
                logger.warning('无法保存网页凭证')
                return '，本次运行可用，但保存凭证失败'
        return ''

    async def configure_remember(request: web.Request):
        kind = request.match_info['kind']
        if not CREDENTIAL_STORAGE_SUPPORTED:
            return web.json_response({'error': '当前系统不支持保存网页凭证。'}, status=400)
        if request.content_type != 'application/json':
            return web.json_response({'error': '请求格式应为 JSON。'}, status=415)
        try:
            data = RememberInput.model_validate(await request.json())
        except (ValueError, TypeError):
            return web.json_response({'error': '保存选项无效。'}, status=400)
        async with config_lock:
            try:
                await save_credential(kind, data.remember)
            except OSError:
                return web.json_response({'error': '无法更新已保存凭证，请检查项目目录是否可写。'}, status=500)
            remembering[kind] = data.remember
        return web.json_response({'remember': data.remember})

    async def store_account(cookie: str, nickname: str):
        nonlocal current_cookie, account_state, account_revision
        if cookie:
            current_cookie = cookie
        account_state = f'已验证 · {nickname}' if nickname else '登录已验证'
        account_state += await persist_verified('account')
        account_revision += 1

    async def verify_and_store_account(cookie: str):
        async with config_lock:
            try:
                nickname = await asyncio.to_thread(check_account, cookie or current_cookie)
            except ValueError as exc:
                return web.json_response({'error': str(exc)}, status=400)
            await store_account(cookie, nickname)
            return web.json_response({'message': account_state})

    async def configure_account(request: web.Request):
        if request.content_type != 'application/json':
            return web.json_response({'error': '请求格式应为 JSON。'}, status=415)
        try:
            data = AccountInput.model_validate(await request.json())
        except (ValueError, TypeError):
            return web.json_response({'error': 'Cookie 格式或长度无效。'}, status=400)
        return await verify_and_store_account(data.cookie.get_secret_value().strip())

    async def edge_pair(request: web.Request):
        now = monotonic()
        for key, (origin, expires) in tuple(edge_tickets.items()):
            if expires <= now or origin == request.headers['Origin']:
                del edge_tickets[key]
        if len(edge_tickets) >= 16:
            return web.json_response({'error': '导入请求过多，请稍后重试。'}, status=429)
        ticket = token_urlsafe(32)
        edge_tickets[ticket] = (request.headers['Origin'], now + 30)
        return web.json_response({'protocol': 'sfacg-edge-v1', 'ticket': ticket})

    async def edge_import(request: web.Request):
        if request.content_type != 'application/json':
            return web.json_response({'error': '请求格式应为 JSON。'}, status=415)
        try:
            data = EdgeImport.model_validate(await request.json())
        except (ValueError, TypeError):
            return web.json_response({'error': '导入数据格式无效。'}, status=400)
        origin, expires = edge_tickets.get(data.ticket, ('', 0))
        if origin != request.headers['Origin'] or expires <= monotonic():
            return web.json_response({'error': '导入请求已失效，请重新点击导入。'}, status=403)
        del edge_tickets[data.ticket]
        cookie = data.cookie.get_secret_value().strip()
        if not cookie:
            return web.json_response({'error': '当前 Edge 没有可导入的菠萝包登录。'}, status=400)
        return await verify_and_store_account(cookie)

    async def configure_model(request: web.Request):
        nonlocal current_model, model_state
        if request.content_type != 'application/json':
            return web.json_response({'error': '请求格式应为 JSON。'}, status=415)
        try:
            data = await request.json()
            model = ModelInput.model_validate(data) if data else None
        except (ValueError, TypeError):
            return web.json_response({'error': '请填写有效的 API 地址、模型名称和 API Key。'}, status=400)
        async with config_lock:
            available = current_model or default_model()
            if model and not model.api_key.get_secret_value().strip() and available:
                if model.base_url.strip().rstrip('/') == available.base_url.strip().rstrip('/'):
                    model.api_key = available.api_key
            model = model or available
            if model is None:
                return web.json_response({'error': '请先填写 API 地址、模型名称和 API Key。'}, status=400)
            try:
                await asyncio.to_thread(check_model, model)
            except Exception as exc:
                return web.json_response({'error': model_error(exc)}, status=400)
            current_model = model
            model_state = f'连接通过 · {model.model.strip()}'
            model_state += await persist_verified('model')
            return web.json_response({'message': model_state, 'base_url': model.base_url, 'model': model.model})

    async def index(_):
        return web.Response(text=PAGE.read_text(encoding='utf-8'), content_type='text/html')

    async def cookie_guide_image(_):
        return web.FileResponse(WEB_COOKIE_GUIDE_IMAGE)

    async def current_job(_):
        return web.json_response(state)

    async def download_file(request: web.Request):
        if request.match_info['job'] != state.get('id') or state.get('status') != 'done':
            raise web.HTTPNotFound()
        path = files.get(request.match_info['format'])
        if path is None or not path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={
            'Content-Disposition': content_disposition_header('attachment', filename=path.name),
        })

    async def download_project_file(request: web.Request):
        try:
            directory = project_path(output_dir, request.match_info['book'], request.match_info['project'])
            path = project_exports(directory).get(request.match_info['format'])
        except OSError:
            path = None
        if not path:
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={
            'Content-Disposition': content_disposition_header('attachment', filename=path.name),
        })

    async def project_diagnostic_image(request: web.Request):
        try:
            directory = project_path(output_dir, request.match_info['book'], request.match_info['project'])
            project = await asyncio.to_thread(WebProject.load, directory)
            key = request.match_info['chapter']
            status = project.state.chapters.get(key)
            path = project.diagnostic_image(key)
            if status and status.diagnostic and status.diagnostic.has_image and path.is_file() and path.resolve() == path:
                return web.FileResponse(path, headers={'Content-Type': 'image/png'})
        except (OSError, ValueError):
            pass
        raise web.HTTPNotFound()

    async def cleanup(_):
        stopped.set()
        if task:
            await task

    app.add_routes([
        web.get('/', index),
        web.get('/assets/cookie-guide.png', cookie_guide_image),
        web.post('/api/catalog', chapter_catalog),
        web.get('/api/job', current_job),
        web.post('/api/job', start_job),
        web.post('/api/job/{run}/stop', stop_job),
        web.get('/api/projects', projects_index),
        web.post('/api/projects/delete-all', remove_all_projects),
        web.get('/api/projects/{book}/{project}', project_details),
        web.get('/api/projects/{book}/{project}/files/{format}', download_project_file),
        web.get('/api/projects/{book}/{project}/diagnostics/{chapter}', project_diagnostic_image),
        web.post('/api/projects/{book}/{project}/retry', retry_project),
        web.post('/api/projects/{book}/{project}/delete', remove_project),
        web.get('/api/settings', config_status),
        web.post('/api/settings/account', configure_account),
        web.post(EDGE_PAIR, edge_pair),
        web.post(EDGE_IMPORT, edge_import),
        web.post('/api/settings/model', configure_model),
        web.post('/api/settings/remember/{kind:account|model}', configure_remember),
        web.get('/files/{job}/{format}', download_file),
    ])
    app.on_cleanup.append(cleanup)
    return app


def main():
    parser = argparse.ArgumentParser(description='菠萝包轻小说本地下载界面')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--open-browser', action='store_true', help='服务启动后打开默认浏览器')
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error('--port 须介于 1 和 65535 之间')

    def on_ready(message: str):
        print(message, flush=True)
        if args.open_browser:
            url = f'http://127.0.0.1:{args.port}/'
            try:
                opened = webbrowser.open(url)
            except (OSError, webbrowser.Error):
                opened = False
            if not opened:
                logger.warning(f'无法自动打开浏览器，请手动访问 {url}')

    web.run_app(create_app(), host='127.0.0.1', port=args.port, access_log=None, print=on_ready)


if __name__ == '__main__':
    main()
