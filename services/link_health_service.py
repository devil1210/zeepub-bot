import asyncio
import logging
import os
import re
import unicodedata
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select, text

from config.config_settings import config
from core.db_manager_pg import pg_manager
from models.communications import PublicationChannel
from models.library import Book, LibrarySource

logger = logging.getLogger(__name__)

_LINK_LOG_PATH = Path("logs/link_health.log")
_DL_DOMAIN = (getattr(config, "DL_DOMAIN", None) or "dl.zeepubs.com").strip().rstrip("/")
_DL_REGEX = re.compile(rf"{re.escape(_DL_DOMAIN)}/([a-zA-Z0-9_-]+)")


def _get_health_logger() -> logging.Logger:
    """Devuelve un logger dedicado con rotación en logs/link_health.log."""
    health_logger = logging.getLogger("zeepub.link_health")
    if not health_logger.handlers:
        _LINK_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            _LINK_LOG_PATH, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        handler.setFormatter(formatter)
        health_logger.addHandler(handler)
        health_logger.setLevel(logging.INFO)
        health_logger.propagate = True
    return health_logger


def _norm_path(value: str | None) -> str:
    return unicodedata.normalize("NFKC", value or "").lower().strip()


def _norm_title(value: str | None) -> str:
    if not value:
        return ""
    cleaned = (
        value.replace("’", "'")
        .replace("‘", "'")
        .replace("“", '"')
        .replace("”", '"')
        .replace("–", "-")
        .replace("—", "-")
    )
    cleaned = unicodedata.normalize("NFKD", cleaned)
    cleaned = "".join(c for c in cleaned if not unicodedata.combining(c))
    return cleaned.lower().strip(" -─—:.,¡!¿?")


def _extract_title_candidates(message: str) -> list[str]:
    lines = [line.strip() for line in (message or "").strip().split("\n") if line.strip()]
    if not lines:
        return []
    first_line = re.sub(r"^(?:epubs?\s+de:\s*|[📚📖]\s*)", "", lines[0], flags=re.IGNORECASE)
    candidates: list[str] = []
    for part in re.split(r"[║|]", first_line):
        cleaned = re.sub(
            r"[-─—]?\s*(?:volumen|vol|volume|v|tomo)\s*[\.\-:]?\s*\d+(?:\.\d+)?.*$",
            "",
            part,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(r"\s+epubs?.*$", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\[.*?\]", "", cleaned)
        cleaned = cleaned.strip(" -─—:.,¡!¿?")
        if len(cleaned) >= 3:
            candidates.append(cleaned)
    return candidates


def _extract_volume(message: str) -> float | None:
    match = re.search(
        r"(?:volumen|vol|volume|tomo|v)\s*[\.\-:]?\s*(\d+(?:\.\d+)?)",
        message or "",
        flags=re.IGNORECASE,
    )
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def _token_boundary_match(needle: str, haystack: str) -> bool:
    if needle == haystack:
        return True
    if len(needle) < 5 or len(haystack) < 5:
        return False
    pattern = rf"(?:^|[\s:\-─—·]){re.escape(needle)}(?:$|[\s:\-─—·])"
    return bool(re.search(pattern, haystack))


def _match_book_for_caption(
    caption: str,
    books: list[Book],
    series_book_counts: dict[str, int],
    extra_title: str = "",
) -> Book | None:
    vol = _extract_volume(caption)
    raw_cands = _extract_title_candidates(caption)
    if extra_title:
        raw_cands.extend(_extract_title_candidates(extra_title))
    norm_cands = [_norm_title(c) for c in raw_cands if len(_norm_title(c)) >= 3]
    if not norm_cands:
        return None

    cap_lower = (caption or "").lower()
    wants_color = "color" in cap_lower
    wants_bw = "b&n" in cap_lower or "blanco y negro" in cap_lower or "normal" in cap_lower

    best_score = 0
    best_book: Book | None = None
    for book in books:
        if vol is not None:
            if book.volume is None or abs(book.volume - vol) > 0.01:
                continue
        else:
            # Sin volumen explícito: solo aceptar tomos únicos o series de 1 solo libro
            series_key = _norm_title(book.series_spanish or book.series_english or book.title)
            if book.volume is not None and series_book_counts.get(series_key, 2) > 1:
                continue

        titles = [
            _norm_title(book.title),
            _norm_title(book.series_spanish),
            _norm_title(book.series_english),
        ]
        titles = [t for t in titles if len(t) >= 3]
        score = 0
        for cand in norm_cands:
            for bt in titles:
                if cand == bt:
                    score = max(score, 100)
                elif _token_boundary_match(cand, bt) or _token_boundary_match(bt, cand):
                    score = max(score, 88)

        if score < 85:
            continue

        # Desempate por edición/color/fansub
        b_color = (book.color_mode or "").lower()
        b_fname = (book.filename or "").lower()
        if wants_color:
            score += 20 if (b_color == "color" or "color" in b_fname) else -15
        elif wants_bw:
            score += 20 if (b_color == "bw" or "normal" in b_fname or "b&n" in b_fname) else -10

        if book.translator and book.translator.lower() in cap_lower:
            score += 10
        if book.layout_by and book.layout_by.lower() in cap_lower:
            score += 10

        if score > best_score:
            best_score = score
            best_book = book

    return best_book


class LinkHealthService:
    """Servicio determinista de auditoría y auto-curación de enlaces (DB + Disco + Facebook)."""

    _lock = asyncio.Lock()

    @classmethod
    def _index_library_files(
        cls, library_roots: list[str]
    ) -> tuple[set[str], dict[str, str], dict[str, list[str]]]:
        exact_paths: set[str] = set()
        by_path: dict[str, str] = {}
        by_name: dict[str, list[str]] = {}

        for root_dir in library_roots:
            if not root_dir or not os.path.exists(root_dir):
                continue
            for root, _, files in os.walk(root_dir):
                for fname in files:
                    if fname.lower().endswith(".epub"):
                        full = os.path.join(root, fname)
                        exact_paths.add(full)
                        by_path[_norm_path(full)] = full
                        by_name.setdefault(_norm_path(fname), []).append(full)
        return exact_paths, by_path, by_name

    @classmethod
    async def _get_library_roots(cls) -> list[str]:
        async with pg_manager.get_session() as session:
            res = await session.execute(
                select(LibrarySource.path).where(LibrarySource.is_active.is_(True))
            )
            roots = [r[0] for r in res.fetchall() if r[0]]
        for fallback in ("/library", "data/library/downloads"):
            if fallback not in roots and os.path.exists(fallback):
                roots.append(fallback)
        return roots

    @classmethod
    async def _repair_database_paths(
        cls, hlog: logging.Logger
    ) -> tuple[dict[str, int], set[str]]:
        roots = await cls._get_library_roots()
        exact_paths, by_path, by_name = await asyncio.to_thread(
            cls._index_library_files, roots
        )
        if not exact_paths:
            hlog.warning(f"No se encontraron archivos .epub en rutas activas: {roots}")
            return {
                "books_fixed": 0,
                "books_missing": 0,
                "maps_fixed": 0,
                "maps_missing": 0,
            }, exact_paths

        books_fixed = 0
        books_missing = 0
        maps_fixed = 0
        maps_missing = 0

        async with pg_manager.get_session() as session:
            res_books = await session.execute(select(Book))
            books = list(res_books.scalars().all())
            assigned_paths: set[str] = {
                b.filepath for b in books if b.filepath and b.filepath in exact_paths
            }

            for book in books:
                if book.filepath and book.filepath in exact_paths:
                    continue
                target = by_path.get(_norm_path(book.filepath))
                if not target and book.filename:
                    candidates = by_name.get(_norm_path(book.filename), [])
                    if len(candidates) == 1:
                        target = candidates[0]
                if target and target in exact_paths and target not in assigned_paths:
                    book.filepath = target
                    book.filename = os.path.basename(target)
                    assigned_paths.add(target)
                    books_fixed += 1
                    hlog.info(f"Ruta corregida en books: {book.title} (Vol {book.volume}) -> {target}")
                elif target and target in exact_paths and target in assigned_paths:
                    # Archivo renombrado ya re-escaneado: preservar short_link en url_mappings y podar duplicado
                    if book.short_link:
                        await session.execute(
                            text("""
                                INSERT INTO url_mappings (hash, url, book_title, series_name, volume_number, is_valid)
                                VALUES (:hash, :url, :title, :series, :volume, true)
                                ON CONFLICT (hash) DO UPDATE SET
                                    url = EXCLUDED.url,
                                    book_title = EXCLUDED.book_title,
                                    series_name = EXCLUDED.series_name,
                                    volume_number = EXCLUDED.volume_number,
                                    is_valid = true;
                            """),
                            {
                                "hash": book.short_link,
                                "url": target,
                                "title": book.title,
                                "series": book.series_spanish or book.series_english or "",
                                "volume": str(book.volume) if book.volume is not None else "",
                            },
                        )
                    from services.scanner.library_scanner import LibraryScanner

                    await LibraryScanner._cleanup_book_references(session, book.id)
                    await session.delete(book)
                    books_fixed += 1
                    hlog.info(
                        f"Duplicado huérfano eliminado en books ({book.short_link}): "
                        f"{book.title} (Vol {book.volume}) -> preservado hacia {target}"
                    )
                else:
                    books_missing += 1
                    hlog.warning(f"Archivo faltante o colisión en books: {book.title} | {book.filepath}")

            res_maps = await session.execute(text("SELECT hash, url, book_title FROM url_mappings;"))
            for url_hash, url_val, title in res_maps.fetchall():
                if not (url_val.startswith("/") or url_val.startswith("./")):
                    continue
                if url_val in exact_paths:
                    continue
                target = by_path.get(_norm_path(url_val))
                if not target:
                    candidates = by_name.get(_norm_path(os.path.basename(url_val)), [])
                    if candidates:
                        target = candidates[0]
                if target and target in exact_paths:
                    await session.execute(
                        text("UPDATE url_mappings SET url = :u, is_valid = true WHERE hash = :h"),
                        {"u": target, "h": url_hash},
                    )
                    maps_fixed += 1
                    hlog.info(f"Ruta corregida en url_mappings ({url_hash} - {title}): {target}")
                else:
                    maps_missing += 1
                    hlog.warning(f"Archivo faltante en url_mappings ({url_hash}): {url_val}")

        return {
            "books_fixed": books_fixed,
            "books_missing": books_missing,
            "maps_fixed": maps_fixed,
            "maps_missing": maps_missing,
        }, exact_paths

    @classmethod
    async def _fb_get_with_retry(
        cls,
        client: httpx.AsyncClient,
        url: str,
        params: dict[str, str] | None,
        hlog: logging.Logger,
    ) -> dict[str, Any] | None:
        for attempt in range(3):
            try:
                resp = await client.get(url, params=params)
                if resp.status_code == 200:
                    return resp.json()
                body = resp.text[:200]
                if resp.status_code in (429, 500, 502, 503) or any(
                    code in body for code in ('"code":4', '"code":17', '"code":32', '"code":613')
                ):
                    wait = 2 ** (attempt + 1)
                    hlog.warning(f"FB rate/server limit ({resp.status_code}), reintentando en {wait}s...")
                    await asyncio.sleep(wait)
                    continue
                hlog.warning(f"FB Graph API HTTP {resp.status_code} en {url.split('?')[0]}: {body}")
                return None
            except httpx.RequestError as exc:
                wait = 2 ** attempt
                hlog.warning(f"Error de red FB ({exc}), reintento {attempt + 1}/3 en {wait}s")
                await asyncio.sleep(wait)
        return None

    @classmethod
    async def _fetch_facebook_items(
        cls, token: str, page_id: str, hlog: logging.Logger
    ) -> list[tuple[str, str, str]]:
        items: list[tuple[str, str, str]] = []
        async with httpx.AsyncClient(timeout=20.0) as client:
            url: str | None = f"https://graph.facebook.com/v21.0/{page_id}/published_posts"
            params: dict[str, str] | None = {
                "access_token": token,
                "fields": "id,message",
                "limit": "100",
            }
            while url:
                data = await cls._fb_get_with_retry(client, url, params, hlog)
                params = None
                if not data:
                    break
                for post in data.get("data", []):
                    msg = post.get("message", "") or ""
                    for url_hash in _DL_REGEX.findall(msg):
                        items.append((url_hash, msg, ""))
                url = data.get("paging", {}).get("next")

            albums: list[dict[str, Any]] = []
            alb_url: str | None = f"https://graph.facebook.com/v21.0/{page_id}/albums"
            alb_params: dict[str, str] | None = {
                "access_token": token,
                "fields": "id,name",
                "limit": "100",
            }
            while alb_url:
                data = await cls._fb_get_with_retry(client, alb_url, alb_params, hlog)
                alb_params = None
                if not data:
                    break
                albums.extend(data.get("data", []))
                alb_url = data.get("paging", {}).get("next")

            sem = asyncio.Semaphore(4)

            async def fetch_album(alb: dict[str, Any]) -> list[tuple[str, str, str]]:
                async with sem:
                    alb_name = alb.get("name", "") or ""
                    p_url: str | None = f"https://graph.facebook.com/v21.0/{alb['id']}/photos"
                    p_params: dict[str, str] | None = {
                        "access_token": token,
                        "fields": "id,name",
                        "limit": "100",
                    }
                    found: list[tuple[str, str, str]] = []
                    while p_url:
                        pdata = await cls._fb_get_with_retry(client, p_url, p_params, hlog)
                        p_params = None
                        if not pdata:
                            break
                        for ph in pdata.get("data", []):
                            cap = ph.get("name", "") or ""
                            for url_hash in _DL_REGEX.findall(cap):
                                found.append((url_hash, cap, alb_name))
                        p_url = pdata.get("paging", {}).get("next")
                    return found

            for album_items in await asyncio.gather(*(fetch_album(a) for a in albums)):
                items.extend(album_items)

        return items

    @classmethod
    async def _heal_facebook_links(
        cls, exact_paths: set[str], hlog: logging.Logger
    ) -> tuple[set[str], int, list[str]]:
        # 1. Leer canal, libros y mappings en una sesión corta antes de llamar a Meta
        async with pg_manager.get_session() as session:
            res_chan = await session.execute(
                select(PublicationChannel).where(
                    PublicationChannel.platform == "facebook",
                    PublicationChannel.is_active.is_(True),
                )
            )
            chan = res_chan.scalars().first()
            if not chan or not chan.config:
                hlog.info("Canal de Facebook inactivo o sin configuración; se omite auditoría FB.")
                return set(), 0, []

            token = str(
                chan.config.get("page_access_token") or chan.config.get("access_token") or ""
            )
            if not token:
                hlog.info("Canal de Facebook sin token válido; se omite auditoría FB.")
                return set(), 0, []
            page_id = str(chan.target_id)

            res_books = await session.execute(select(Book))
            books = list(res_books.scalars().all())

            res_maps = await session.execute(
                text("SELECT hash FROM url_mappings WHERE is_valid = true;")
            )
            known_maps = {row[0] for row in res_maps.fetchall()}

        # 2. Consultar Graph API fuera de transacción DB
        fb_items = await cls._fetch_facebook_items(token, page_id, hlog)

        books_by_short = {b.short_link: b for b in books if b.short_link}
        series_counts: dict[str, int] = {}
        for b in books:
            key = _norm_title(b.series_spanish or b.series_english or b.title)
            series_counts[key] = series_counts.get(key, 0) + 1

        fb_hashes: set[str] = set()
        seen_orphans: set[str] = set()
        to_upsert: list[dict[str, str]] = []
        unmatched: list[str] = []

        for url_hash, caption, alb_name in fb_items:
            fb_hashes.add(url_hash)
            if url_hash in books_by_short or url_hash in known_maps or url_hash in seen_orphans:
                continue
            seen_orphans.add(url_hash)

            matched = _match_book_for_caption(
                caption, books, series_counts, extra_title=alb_name
            )
            if matched and matched.filepath and matched.filepath in exact_paths:
                to_upsert.append(
                    {
                        "hash": url_hash,
                        "url": matched.filepath,
                        "title": matched.title,
                        "series": matched.series_spanish or matched.series_english or "",
                        "volume": str(matched.volume) if matched.volume is not None else "",
                    }
                )
                known_maps.add(url_hash)
                hlog.info(
                    f"Auto-curado hash FB '{url_hash}' -> {matched.title} (Vol {matched.volume})"
                )
            else:
                unmatched.append(url_hash)
                first_line = (caption.strip().split("\n")[0] if caption else "")[:60]
                hlog.warning(f"Hash FB huérfano sin match: '{url_hash}' | {first_line}")

        # 3. Persistir en una segunda sesión corta
        if to_upsert:
            async with pg_manager.get_session() as session:
                for row in to_upsert:
                    await session.execute(
                        text("""
                            INSERT INTO url_mappings (hash, url, book_title, series_name, volume_number, is_valid)
                            VALUES (:hash, :url, :title, :series, :volume, true)
                            ON CONFLICT (hash) DO UPDATE SET
                                url = EXCLUDED.url,
                                book_title = EXCLUDED.book_title,
                                series_name = EXCLUDED.series_name,
                                volume_number = EXCLUDED.volume_number,
                                is_valid = true;
                        """),
                        row,
                    )

        return fb_hashes, len(to_upsert), unmatched

    @classmethod
    async def _verify_link_resolution(
        cls, exact_paths: set[str], fb_hashes: set[str], hlog: logging.Logger
    ) -> tuple[int, list[tuple[str, str]]]:
        """Valida deterministamente que cada hash resuelva a un archivo existente (sin self-HTTP)."""
        async with pg_manager.get_session() as session:
            res_books = await session.execute(select(Book.short_link, Book.filepath))
            book_map = {r[0]: r[1] for r in res_books.fetchall() if r[0]}
            res_maps = await session.execute(
                text("SELECT hash, url FROM url_mappings WHERE is_valid = true;")
            )
            url_map = {r[0]: r[1] for r in res_maps.fetchall()}

        all_hashes = set(book_map.keys()) | set(url_map.keys()) | fb_hashes
        failed: list[tuple[str, str]] = []

        for url_hash in all_hashes:
            if url_hash in url_map:
                target = url_map[url_hash]
                if (target.startswith("/") or target.startswith("./")) and target not in exact_paths:
                    failed.append((url_hash, "mapping_file_missing"))
            elif url_hash in book_map:
                target = book_map[url_hash]
                if not target or target not in exact_paths:
                    failed.append((url_hash, "book_file_missing"))
            else:
                failed.append((url_hash, "unresolved_fb_hash"))

        for url_hash, reason in failed:
            hlog.error(f"Enlace roto '{url_hash}': {reason}")

        return len(all_hashes), failed

    @classmethod
    async def run_full_check(
        cls,
        bot=None,
        trigger: str = "scheduled",
        include_facebook: bool = True,
    ) -> dict[str, Any]:
        """Ejecuta auditoría y auto-curación determinista de enlaces (DB + Disco + Facebook)."""
        if cls._lock.locked():
            logger.info("LinkHealthService ya está en ejecución; se omite invocación duplicada.")
            return {"status": "skipped", "reason": "already_running"}

        async with cls._lock:
            hlog = _get_health_logger()
            started_at = datetime.now()
            hlog.info(
                f"=== Iniciando auditoría de enlaces (trigger={trigger}, fb={include_facebook}) ==="
            )

            db_stats, exact_paths = await cls._repair_database_paths(hlog)

            fb_hashes: set[str] = set()
            fb_healed = 0
            fb_unmatched: list[str] = []
            if include_facebook:
                fb_hashes, fb_healed, fb_unmatched = await cls._heal_facebook_links(
                    exact_paths, hlog
                )

            total_checked, failed_links = await cls._verify_link_resolution(
                exact_paths, fb_hashes, hlog
            )

            elapsed = (datetime.now() - started_at).total_seconds()
            summary: dict[str, Any] = {
                "status": "ok" if not failed_links else "degraded",
                "trigger": trigger,
                "elapsed_seconds": round(elapsed, 2),
                "total_checked": total_checked,
                "links_ok": total_checked - len(failed_links),
                "links_failed_count": len(failed_links),
                "links_failed": failed_links[:20],
                "fb_hashes_found": len(fb_hashes),
                "fb_healed": fb_healed,
                "fb_unmatched": fb_unmatched[:20],
                **db_stats,
            }

            hlog.info(
                f"=== Auditoría finalizada en {elapsed:.1f}s | "
                f"Verificados={total_checked}, OK={summary['links_ok']}, Fallidos={len(failed_links)} | "
                f"Reparados(books={db_stats['books_fixed']}, maps={db_stats['maps_fixed']}, fb={fb_healed}) ==="
            )

            has_changes = (
                db_stats["books_fixed"] > 0
                or db_stats["maps_fixed"] > 0
                or fb_healed > 0
                or len(failed_links) > 0
            )
            if bot and has_changes:
                await cls._notify_admins(bot, summary)

            return summary

    @classmethod
    async def _notify_admins(cls, bot, summary: dict[str, Any]) -> None:
        status_icon = "✅" if summary["links_failed_count"] == 0 else "⚠️"
        msg = (
            f"{status_icon} <b>Auditoría Automática de Enlaces</b> (<i>{summary['trigger']}</i>)\n\n"
            f"🔗 <b>Verificados:</b> {summary['links_ok']} / {summary['total_checked']} OK\n"
            f"🛠️ <b>Auto-reparados:</b> {summary['books_fixed']} libros, "
            f"{summary['maps_fixed']} mappings, {summary['fb_healed']} enlaces FB\n"
        )
        if summary["links_failed_count"] > 0:
            failed_list = ", ".join(h for h, _ in summary["links_failed"][:5])
            msg += f"❌ <b>Fallidos ({summary['links_failed_count']}):</b> <code>{failed_list}</code>\n"
        msg += f"📄 Log: <code>logs/link_health.log</code> ({summary['elapsed_seconds']}s)"

        for admin_id in config.status_notification_users:
            try:
                await bot.send_message(chat_id=admin_id, text=msg, parse_mode="HTML")
            except Exception as exc:
                logger.error(f"Error notificando auditoría de enlaces a {admin_id}: {exc}")
