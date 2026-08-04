from __future__ import annotations

import html
import json
import re
import shutil
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable, Iterable, Optional

from smithanatool_qt.tabs.parsers.kakao.shared.api.kakao_api import KakaoPageApi, is_kakao_auth_error
from smithanatool_qt.tabs.parsers.kakao.manhwa.platform.download import (
    _download_binary,
    _download_images_from_list,
)
from smithanatool_qt.tabs.parsers.kakao.shared.episodes.map_content import picker_rows_from_episode_map
from smithanatool_qt.tabs.parsers.kakao.shared.runner.bootstrap import (
    KakaoSeriesRuntime,
    load_episode_rows,
    prepare_series_runtime,
)
from smithanatool_qt.tabs.parsers.kakao.shared.tickets.runtime import ensure_product_access
from smithanatool_qt.tabs.parsers.kakao.shared.utils.kakao_common import (
    compute_workers,
    ensure_dir,
    repair_mojibake_text,
    safe_name,
)


def _save_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8-sig')


KakaoNovelApi = KakaoPageApi


def _build_resource_url(base_url: str, secure_url: str) -> str:
    if not secure_url:
        raise RuntimeError('Пустой secureUrl')

    secure_url = str(secure_url).strip()
    base_url = str(base_url).strip()

    if secure_url.startswith('http://') or secure_url.startswith('https://'):
        return secure_url
    if base_url.endswith('=') or '?kid=' in base_url:
        return f'{base_url}{secure_url}'
    if base_url.endswith('/'):
        return f"{base_url}{secure_url.lstrip('/')}"
    return f"{base_url}/{secure_url.lstrip('/')}"


def _build_inline_image_url(src_key: str) -> str:
    src_key = str(src_key or '').strip()
    if not src_key:
        raise RuntimeError('Пустой imageSrcKey')
    return f'https://dn-img-page.kakao.com/download/resource?kid={src_key}&v=1'


def _safe_image_file_name(index: int, image_filename: str) -> str:
    raw = safe_name(image_filename or f'image_{index:03d}.jpg')
    stem = Path(raw).stem or f'image_{index:03d}'
    ext = Path(raw).suffix or '.jpg'
    if len(ext) > 10:
        ext = '.jpg'
    return f'{index:03d}_{stem}{ext.lower()}'


def _get_payload_paragraphs(payload: dict) -> list[dict]:
    candidates = [
        payload.get('paragraphList'),
        (payload.get('contentInfo') or {}).get('paragraphList'),
        (payload.get('result') or {}).get('paragraphList'),
        ((payload.get('result') or {}).get('contentInfo') or {}).get('paragraphList'),
    ]
    for paragraphs in candidates:
        if isinstance(paragraphs, list):
            return [p for p in paragraphs if isinstance(p, dict)]
    return []


def _viewer_data_payload(viewer_root: dict) -> dict:
    if not isinstance(viewer_root, dict):
        return {}
    data = viewer_root.get('viewerData') or viewer_root.get('viewer_data') or {}
    return data if isinstance(data, dict) else {}


def _viewer_data_type(viewer_data: dict) -> str:
    explicit_type = str(viewer_data.get('__typename') or viewer_data.get('type') or '').strip()
    if explicit_type:
        return explicit_type

    image_data = viewer_data.get('imageDownloadData') or viewer_data.get('image_download_data') or {}
    if isinstance(image_data, dict) and isinstance(image_data.get('files'), list):
        return 'ImageViewerData'

    contents = viewer_data.get('contentsList') or viewer_data.get('contents_list')
    ats_server_url = viewer_data.get('atsServerUrl') or viewer_data.get('ats_server_url')
    if ats_server_url and isinstance(contents, list):
        return 'TextViewerData'

    return ''


def _extract_inline_text(node: dict) -> list[str]:
    out: list[str] = []
    txt = node.get('text')
    if isinstance(txt, str) and txt:
        out.append(txt)
    for child in node.get('childParagraphList') or []:
        if isinstance(child, dict):
            out.extend(_extract_inline_text(child))
    return out


def _paragraph_to_text(paragraph: dict) -> str:
    parts: list[str] = []
    txt = paragraph.get('text')
    if isinstance(txt, str) and txt:
        parts.append(txt)
    for child in paragraph.get('childParagraphList') or []:
        if isinstance(child, dict):
            parts.extend(_extract_inline_text(child))
    line = ''.join(parts)
    line = repair_mojibake_text(line)
    line = html.unescape(line)
    line = line.replace(' ', ' ').replace('&nbsp;', ' ')
    line = re.sub(r'[ \t]+', ' ', line)
    return line.strip()


def flatten_text_payload(payload: dict) -> str:
    paragraphs = _get_payload_paragraphs(payload)
    out: list[str] = []
    for p in paragraphs:
        line = _paragraph_to_text(p)
        if not line or line == '&nbsp;':
            continue
        out.append(line)
    return '\n\n'.join(out).strip()


_TEXT_BLOCK_TYPES = {'P', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'LI', 'BLOCKQUOTE'}


def _iter_mixed_blocks(node: dict):
    node_type = str(node.get('type') or '').upper()

    if node_type == 'IMG':
        image = node.get('image') or {}
        src_key = str(image.get('imageSrcKey') or '').strip()
        if src_key:
            yield {
                'kind': 'image',
                'src_key': src_key,
                'filename': str(image.get('imageFilename') or '').strip(),
                'width': int(image.get('imageWidth') or 0),
                'height': int(image.get('imageHeight') or 0),
                'is_cover': bool(image.get('isCover')),
            }
        return

    if node_type in _TEXT_BLOCK_TYPES:
        text = _paragraph_to_text(node)
        if text and text != '&nbsp;':
            yield {'kind': 'text', 'text': text}
        return

    for child in node.get('childParagraphList') or []:
        if isinstance(child, dict):
            yield from _iter_mixed_blocks(child)


def _extract_mixed_blocks(payload: dict) -> list[dict]:
    out: list[dict] = []
    for paragraph in _get_payload_paragraphs(payload):
        out.extend(_iter_mixed_blocks(paragraph))
    return out


def _normalize_product_ids(chapters: Optional[Iterable[str]]) -> list[int]:
    out: list[int] = []
    seen: set[int] = set()
    for raw in chapters or []:
        s = str(raw).strip()
        if not s:
            continue
        if not s.isdigit():
            raise RuntimeError(f'Некорректный product_id: {s}')
        pid = int(s)
        if pid not in seen:
            out.append(pid)
            seen.add(pid)
    return out


def _extract_image_urls_from_viewer_data(viewer_data: dict) -> list[str]:
    image_data = viewer_data.get('imageDownloadData') or viewer_data.get('image_download_data') or {}
    files = image_data.get('files') or []
    rows = [row for row in files if isinstance(row, dict)]
    rows.sort(key=lambda row: (int(row.get('no', 0) or 0), str(row.get('secureUrl') or '')))

    out: list[str] = []
    seen: set[str] = set()
    for row in rows:
        url = str(row.get('secureUrl') or row.get('secure_url') or '').strip()
        if not url or url in seen:
            continue
        seen.add(url)
        out.append(url)
    return out


def _download_image_viewer_product(
    api: KakaoNovelApi,
    series_id: int,
    product_id: int,
    viewer_root: dict,
    viewer_data: dict,
    ready: dict,
    series_dir: Path,
    cache_dir: Path,
    log: Callable[[str], None],
    stop_flag: Optional[Callable[[], bool]] = None,
    auto_threads: bool = True,
    threads: int = 4,
) -> Path:
    item = viewer_root.get('item') or {}
    title = item.get('title') or f'product_{product_id}'
    safe_title = safe_name(title)

    product_cache_dir = ensure_dir(cache_dir / f'product_{product_id}')
    _save_json(product_cache_dir / 'viewer_data.json', viewer_root)
    _save_json(product_cache_dir / 'ready_to_use.json', ready)

    urls = _extract_image_urls_from_viewer_data(viewer_data)
    if not urls:
        raise RuntimeError(f'product_id={product_id}: imageDownloadData.files пуст')

    out_dir = ensure_dir(series_dir / safe_title)
    referer = api.viewer_url(series_id, product_id)
    log(f'[INFO] productId={product_id}: image-viewer, страниц={len(urls)}')

    saved = _download_images_from_list(
        urls,
        str(out_dir),
        referer=referer,
        cookie_raw=getattr(api, '_cookie_raw', None),
        min_width=0,
        log=log,
        stop_flag=stop_flag,
        auto_threads=auto_threads,
        threads=threads,
    )
    if saved <= 0:
        raise RuntimeError(f'product_id={product_id}: изображения не скачаны')

    return out_dir


def _download_part(api: KakaoNovelApi, ats_server_url: str, idx: int, part: dict) -> dict:
    secure_url = str(part.get('secureUrl') or part.get('secure_url') or '').strip()
    chapter_id = int(part.get('chapterId') or part.get('chapter_id') or 0)
    content_id = int(part.get('contentId') or part.get('content_id') or 0)
    if not secure_url:
        return {
            'idx': idx,
            'chapter_id': chapter_id,
            'content_id': content_id,
            'payload': {},
            'text': '',
            'blocks': [],
            'skipped': True,
        }

    full_url = _build_resource_url(ats_server_url, secure_url)
    payload = api.fetch_json(full_url)
    blocks = _extract_mixed_blocks(payload)
    text = '\n\n'.join(
        block['text']
        for block in blocks
        if block.get('kind') == 'text' and str(block.get('text') or '').strip()
    ).strip()
    return {
        'idx': idx,
        'chapter_id': chapter_id,
        'content_id': content_id,
        'payload': payload,
        'text': text,
        'blocks': blocks,
        'skipped': False,
    }


def _fetch_parts_parallel(
    api: KakaoNovelApi,
    parts: list[dict],
    ats_server_url: str,
    log: Callable[[str], None],
    stop_flag: Optional[Callable[[], bool]],
    auto_threads: bool,
    threads: int,
) -> list[dict]:
    if not parts:
        return []

    workers = min(len(parts), compute_workers(auto_threads, threads))
    log(f'[INFO] Количество потоков: {workers}')

    if workers <= 1:
        results = []
        for idx, part in enumerate(parts, 1):
            if stop_flag and stop_flag():
                raise RuntimeError('[CANCEL] Остановлено пользователем.')
            result = _download_part(api, ats_server_url, idx, part)
            results.append(result)
            img_count = sum(1 for block in result['blocks'] if block.get('kind') == 'image')
            log(
                f"[OK] part {idx}/{len(parts)} "
                f"(chapterId={result['chapter_id']}, contentId={result['content_id']}) "
                f"chars={len(result['text'])} imgs={img_count}"
            )
        return results

    results: list[dict] = []
    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_map = {
            executor.submit(_download_part, api, ats_server_url, idx, part): idx
            for idx, part in enumerate(parts, 1)
        }
        for future in as_completed(future_map):
            if stop_flag and stop_flag():
                executor.shutdown(wait=False, cancel_futures=True)
                raise RuntimeError('[CANCEL] Остановлено пользователем.')
            result = future.result()
            results.append(result)
            img_count = sum(1 for block in result['blocks'] if block.get('kind') == 'image')
            log(
                f"[OK] part {result['idx']}/{len(parts)} "
                f"(chapterId={result['chapter_id']}, contentId={result['content_id']}) "
                f"chars={len(result['text'])} imgs={img_count}"
            )

    results.sort(key=lambda x: x['idx'])
    return results


def _download_inline_images(
    image_jobs: list[dict],
    dest_dir: Path,
    referer: str,
    cookie_raw: Optional[str],
    log: Callable[[str], None],
    stop_flag: Optional[Callable[[], bool]],
    auto_threads: bool,
    threads: int,
) -> int:
    if not image_jobs:
        return 0

    ensure_dir(dest_dir)
    workers = min(len(image_jobs), compute_workers(auto_threads, threads))
    log(f'[INFO] Иллюстраций к скачиванию: {len(image_jobs)}')
    if workers > 1:
        log(f'[INFO] Потоки для иллюстраций: {workers}')

    def _task(job: dict) -> tuple[dict, bool]:
        if stop_flag and stop_flag():
            return job, False
        ok, _data = _download_binary(
            job['url'],
            str(dest_dir / job['file_name']),
            referer=referer,
            cookie_raw=cookie_raw,
            origin='https://page.kakao.com',
        )
        return job, ok

    saved = 0
    if workers <= 1:
        for job in image_jobs:
            _job, ok = _task(job)
            if ok:
                saved += 1
                log(f"[SAVE] IMG {job['file_name']}")
            else:
                log(f"[WARN] Не скачана иллюстрация: {job['file_name']}")
        return saved

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(_task, job) for job in image_jobs]
        for future in as_completed(futures):
            if stop_flag and stop_flag():
                executor.shutdown(wait=False, cancel_futures=True)
                raise RuntimeError('[CANCEL] Остановлено пользователем.')
            job, ok = future.result()
            if ok:
                saved += 1
                log(f"[SAVE] IMG {job['file_name']}")
            else:
                log(f"[WARN] Не скачана иллюстрация: {job['file_name']}")

    return saved


def _fetch_one_product_text(
    api: KakaoNovelApi,
    series_id: int,
    product_id: int,
    series_dir: Path,
    cache_dir: Path,
    log: Callable[[str], None],
    stop_flag: Optional[Callable[[], bool]] = None,
    auto_threads: bool = True,
    threads: int = 4,
) -> Path:
    if stop_flag and stop_flag():
        raise RuntimeError('[CANCEL] Остановлено пользователем.')

    ready = api.ready_to_use_ticket(series_id, product_id)
    viewer_root = api.viewer_data(series_id, product_id)
    viewer_data = _viewer_data_payload(viewer_root)
    viewer_type = _viewer_data_type(viewer_data)

    if viewer_type == 'ImageViewerData':
        return _download_image_viewer_product(
            api=api,
            series_id=series_id,
            product_id=product_id,
            viewer_root=viewer_root,
            viewer_data=viewer_data,
            ready=ready,
            series_dir=series_dir,
            cache_dir=cache_dir,
            log=log,
            stop_flag=stop_flag,
            auto_threads=auto_threads,
            threads=threads,
        )

    if viewer_type != 'TextViewerData':
        raise RuntimeError(f'product_id={product_id}: viewerData не поддерживается: {viewer_type!r}')

    ats_server_url = viewer_data.get('atsServerUrl') or viewer_data.get('ats_server_url') or ''
    meta_secure_url = viewer_data.get('metaSecureUrl') or viewer_data.get('meta_secure_url') or ''
    contents = viewer_data.get('contentsList') or viewer_data.get('contents_list') or []

    if not ats_server_url:
        raise RuntimeError(f'product_id={product_id}: пустой atsServerUrl')
    if not contents:
        raise RuntimeError(f'product_id={product_id}: contentsList пуст')

    item = viewer_root.get('item') or {}
    title = item.get('title') or f'product_{product_id}'
    safe_title = safe_name(title)

    product_cache_dir = ensure_dir(cache_dir / f'product_{product_id}')
    _save_json(product_cache_dir / 'viewer_data.json', viewer_root)
    _save_json(product_cache_dir / 'ready_to_use.json', ready)

    if meta_secure_url:
        try:
            meta_url = _build_resource_url(ats_server_url, meta_secure_url)
            meta_payload = api.fetch_json(meta_url)
            _save_json(product_cache_dir / 'meta.json', meta_payload)
            log(f'[OK] productId={product_id}')
        except Exception as e:
            log(f'[WARN] Не удалось скачать meta для pid={product_id}: {e}')

    parts = sorted(
        [p for p in contents if isinstance(p, dict)],
        key=lambda x: (int(x.get('chapterId', 0)), int(x.get('contentId', 0))),
    )

    results = _fetch_parts_parallel(
        api=api,
        parts=parts,
        ats_server_url=ats_server_url,
        log=lambda s: log(f'[OK] productId={product_id} {s[5:]}' if s.startswith('[OK] ') else s),
        stop_flag=stop_flag,
        auto_threads=auto_threads,
        threads=threads,
    )

    text_lines: list[str] = []
    image_jobs: list[dict] = []
    image_count = 0
    block_order = 0

    for result in results:
        json_name = f"part_{result['idx']:03d}_ch{result['chapter_id']}_ct{result['content_id']}.json"
        _save_json(product_cache_dir / json_name, result['payload'])

        for block in result.get('blocks') or []:
            block_order += 1
            kind = block.get('kind')
            if kind == 'text':
                text = str(block.get('text') or '').strip()
                if text:
                    text_lines.append(text)
            elif kind == 'image':
                image_count += 1
                file_name = _safe_image_file_name(image_count, str(block.get('filename') or ''))
                src_key = str(block.get('src_key') or '').strip()
                image_jobs.append(
                    {
                        'index': image_count,
                        'src_key': src_key,
                        'file_name': file_name,
                        'url': _build_inline_image_url(src_key),
                    }
                )

    pure_text = '\n\n'.join(x for x in text_lines if x.strip()).strip()

    if not pure_text and not image_jobs:
        raise RuntimeError(f'product_id={product_id}: итоговые данные пусты')

    out_path = series_dir / f'{safe_title}.txt'
    out_path.write_text(pure_text, encoding='utf-8-sig')
    log(f'[SAVE] Сохранён текст: {out_path}')

    if image_jobs:
        image_dir = ensure_dir(series_dir / f'{safe_title}_images')
        referer = api.viewer_url(series_id, product_id)
        saved = _download_inline_images(
            image_jobs=image_jobs,
            dest_dir=image_dir,
            referer=referer,
            cookie_raw=getattr(api, '_cookie_raw', None),
            log=log,
            stop_flag=stop_flag,
            auto_threads=auto_threads,
            threads=threads,
        )
        if saved <= 0:
            log(f'[WARN] product_id={product_id}: найдены иллюстрации, но не удалось скачать ни одной')
        else:
            log(f'[SAVE] Иллюстраций сохранено: {saved} -> {image_dir}')
    elif pure_text:
        log(f'[INFO] productId={product_id}: иллюстрации не найдены')

    return out_path


def list_novel_products_for_picker(
    title_id: str,
    out_dir: str = '',
    on_log: Optional[Callable[[str], None]] = None,
    on_need_login: Optional[Callable[[], None]] = None,
    stop_flag: Optional[Callable[[], bool]] = None,
    wait_continue: Optional[Callable[[], bool]] = None,
) -> list[dict]:
    log = on_log or (lambda *_: None)
    runtime = prepare_series_runtime(
        title_id=title_id,
        out_dir=out_dir,
        on_log=log,
        on_need_login=on_need_login,
        stop_flag=stop_flag,
        wait_continue=wait_continue,
    )
    episode_map_rows, _epmap_path, _created_now = load_episode_rows(
        runtime,
        on_log=log,
        stop_flag=stop_flag,
        sort='desc',
        retries=2,
        use_cache_map=True,
        fallback_to_cache=True,
    )
    if not episode_map_rows:
        raise RuntimeError('Не удалось получить список глав через GraphQL.')
    rows = picker_rows_from_episode_map(episode_map_rows)
    log(f'[OK] Получен список эпизодов: {len(rows)} шт.')
    return rows


def run_novel_parser(
    *,
    title_id: str,
    chapters: Optional[Iterable[str]],
    out_dir: str,
    on_log: Optional[Callable[[str], None]] = None,
    on_need_login: Optional[Callable[[], None]] = None,
    stop_flag: Optional[Callable[[], bool]] = None,
    wait_continue: Optional[Callable[[], bool]] = None,
    auto_threads: bool = True,
    threads: int = 4,
    on_choose_ticket_action: Optional[Callable[[dict], str]] = None,
    delete_cache_after: bool = True,
    runtime: Optional[KakaoSeriesRuntime] = None,
) -> None:
    log = on_log or (lambda s: None)

    if runtime is None:
        runtime = prepare_series_runtime(
            title_id=title_id,
            out_dir=out_dir,
            on_log=log,
            on_need_login=on_need_login,
            stop_flag=stop_flag,
            wait_continue=wait_continue,
        )

    product_ids = _normalize_product_ids(chapters)
    if not product_ids:
        raise RuntimeError('Не переданы product_id для скачивания.')

    def _reauthenticate_runtime() -> KakaoSeriesRuntime:
        state_path = runtime.session_dir / 'kakao_auth.json'
        try:
            if state_path.exists():
                state_path.unlink()
                log(f'[WARN] Удалена устаревшая сессия Kakao: {state_path}')
        except Exception as e:
            log(f'[WARN] Не удалось удалить устаревшую сессию Kakao: {e}')
        return prepare_series_runtime(
            title_id=title_id,
            out_dir=out_dir,
            on_log=log,
            on_need_login=on_need_login,
            stop_flag=stop_flag,
            wait_continue=wait_continue,
        )

    log(f'[INFO] series_id={runtime.series_id}')
    log(f'[INFO] product_ids={product_ids}')

    cache_dir = ensure_dir(runtime.series_dir / 'cache' / 'novel_text')
    saved_paths: list[Path] = []

    try:
        for idx, product_id in enumerate(product_ids, 1):
            if stop_flag and stop_flag():
                raise RuntimeError('[CANCEL] Остановлено пользователем.')

            url = f'https://page.kakao.com/viewer?product_id={product_id}&series_id={runtime.series_id}'
            log(f'[OPEN] {url}')
            for access_attempt in range(2):
                try:
                    access_ok, _ = ensure_product_access(
                        api=runtime.api,
                        series_id=runtime.series_id,
                        product_id=product_id,
                        parser_kind='novel',
                        log=log,
                        stop_flag=stop_flag,
                        chapter_label=f'product_{product_id}',
                        on_choose_action=on_choose_ticket_action,
                    )
                    break
                except Exception as e:
                    if access_attempt == 0 and is_kakao_auth_error(e):
                        log('[WARN] Kakao не принял сохраненную авторизацию. Нужно войти заново.')
                        runtime = _reauthenticate_runtime()
                        continue
                    raise
            if not access_ok:
                continue

            saved = _fetch_one_product_text(
                api=runtime.api,
                series_id=runtime.series_id,
                product_id=product_id,
                series_dir=runtime.series_dir,
                cache_dir=cache_dir,
                log=log,
                stop_flag=stop_flag,
                auto_threads=auto_threads,
                threads=threads,
            )
            saved_paths.append(saved)
    finally:
        if delete_cache_after:
            try:
                if runtime.cache_dir.exists():
                    shutil.rmtree(runtime.cache_dir)
                    log(f'[CACHE] Удалена папка кэша: {runtime.cache_dir}')
            except Exception as e:
                log(f'[WARN] Не удалось удалить папку кэша {runtime.cache_dir}: {e}')

    log(f'[DONE] Готово. Сохранено файлов: {len(saved_paths)}')
