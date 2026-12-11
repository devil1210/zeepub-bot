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
from models.library import Book

logger = logging.getLogger(__name__)

_LINK_LOG_PATH = Path("logs/link_health.log")
_DL_REGEX = re.compile(r"dl\.zeepubs\.com/([a-zA-Z0-9_-]+)")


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
        health_logger.propagate = False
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


def _match_book_for_caption(
    caption: str, books: list[Book], extra_title: str = ""
) -> Book | None:
    vol = _extract_volume(caption)
    raw_cands = _extract_title_candidates(caption)
    if extra_title:
        raw_cands.extend(_extract_title_candidates(extra_title))
    norm_cands = [_norm_title(c) for c in raw_cands if len(_norm_title(c)) >= 3]
    if not norm_cands:
        return None

    best_score = 0
    best_book: Book | None = None
    for book in books:
        if vol is not None and book.volume is not None and abs(book.volume - vol) > 0.01:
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
                elif len(cand) >= 5 and len(bt) >= 5 and (cand in bt or bt in cand):
                    score = max(score, 85)
        if score >= 85 and score > best_score:
            best_score = score
            best_book = book
    return best_book


class LinkHealthService:
    """Servicio determinista de auditoría y auto-curación de enlaces (DB + Facebook + HTTP)."""

    _lock = asyncio.Lock()

    @classmethod
    def _index_library_files(cls) -> tuple[dict[str, str], dict[str, list[str]]]:
        by_path: dict[str, str] = {}
        by_name: dict[str, list[str]] = {}
        configured_dir = getattr(config, "LIBRARY_DIR", None) or "/library"
        library_root = configured_dir if os.path.exists(configured_dir) else "/library"
        if not os.path.exists(library_root):
            return by_path, by_name

        for root, _, files in os.walk(library_root):
            for fname in files:
                if fname.lower().endswith(".epub"):
                    full = os.path.join(root, fname)
                    by_path[_norm_path(full)] = full
                    by_name.setdefault(_norm_path(fname), []).append(full)
        return by_path, by_name

    @classmethod
    async def _repair_database_paths(cls, hlog: logging.Logger) -> dict[str, int]:
        by_path, by_name = await asyncio.to_thread(cls._index_library_files)
        if not by_path:
            hlog.warning("No se encontraron archivos .epub en disco para validar rutas.")
            return {"books_fixed": 0, "books_missing": 0, "maps_fixed": 0, "maps_missing": 0}

        books_fixed = 0
        books_missing = 0
        maps_fixed = 0
        maps_missing = 0

        async with pg_manager.get_session() as session:
            res_books = await session.execute(select(Book))
            for book in res_books.scalars().all():
                if book.filepath and os.path.exists(book.filepath):
                    continue
                target = by_path.get(_norm_path(book.filepath))
                if not target and book.filename:
                    candidates = by_name.get(_norm_path(book.filename), [])
                    if candidates:
                        target = candidates[0]
                if target and os.path.exists(target):
                    book.filepath = target
                    book.filename = os.path.basename(target)
                    books_fixed += 1
                    hlog.info(f"Ruta corregida en books: {book.title} (Vol {book.volume}) -> {target}")
                else:
                    books_missing += 1
                    hlog.warning(f"Archivo faltante en books: {book.title} | {book.filepath}")

            res_maps = await session.execute(text("SELECT hash, url, book_title FROM url_mappings;"))
            for url_hash, url_val, title in res_maps.fetchall():
                if not (url_val.startswith("/") or url_val.startswith("./")):
                    continue
                if os.path.exists(url_val):
                    continue
                target = by_path.get(_norm_path(url_val))
                if not target:
                    candidates = by_name.get(_norm_path(os.path.basename(url_val)), [])
                    if candidates:
                        target = candidates[0]
                if target and os.path.exists(target):
                    await session.execute(
                        text("UPDATE url_mappings SET url = :u, is_valid = true WHERE hash = :h"),
                        {"u": target, "h": url_hash},
                    )
                    maps_fixed += 1
                    hlog.info(f"Ruta corregida en url_mappings ({url_hash} - {title}): {target}")
                else:
                    maps_missing += 1
                    hlog.warning(f"Archivo faltante en url_mappings ({url_hash}): {url_val}")

            await session.commit()

        return {
            "books_fixed": books_fixed,
            "books_missing": books_missing,
            "maps_fixed": maps_fixed,
            "maps_missing": maps_missing,
        }

    @classmethod
    async def _fetch_facebook_items(
        cls, token: str, page_id: str, hlog: logging.Logger
    ) -> list[tuple[str, str, str]]:
        """Retorna lista de (hash, caption, album_name) de muro y álbumes."""
        items: list[tuple[str, str, str]] = []
        async with httpx.AsyncClient(timeout=20.0) as client:
            # 1. Posts del muro
            url: str | None = f"https://graph.facebook.com/v21.0/{page_id}/published_posts"
            params: dict[str, str] | None = {
                "access_token": token,
                "fields": "id,message",
                "limit": "100",
            }
            while url:
                resp = await client.get(url, params=params)
                params = None
                if resp.status_code != 200:
                    hlog.warning(f"Error leyendo published_posts de FB: HTTP {resp.status_code}")
                    break
                data = resp.json()
                for post in data.get("data", []):
                    msg = post.get("message", "") or ""
                    for url_hash in _DL_REGEX.findall(msg):
                        items.append((url_hash, msg, ""))
                url = data.get("paging", {}).get("next")

            # 2. Álbumes y sus fotos
            albums: list[dict[str, Any]] = []
            alb_url: str | None = f"https://graph.facebook.com/v21.0/{page_id}/albums"
            alb_params: dict[str, str] | None = {
                "access_token": token,
                "fields": "id,name",
                "limit": "100",
            }
            while alb_url:
                resp = await client.get(alb_url, params=alb_params)
                alb_params = None
                if resp.status_code != 200:
                    hlog.warning(f"Error leyendo albums de FB: HTTP {resp.status_code}")
                    break
                data = resp.json()
                albums.extend(data.get("data", []))
                alb_url = data.get("paging", {}).get("next")

            sem = asyncio.Semaphore(12)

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
                        try:
                            r = await client.get(p_url, params=p_params)
                            p_params = None
                            if r.status_code != 200:
                                break
                            pdata = r.json()
                            for ph in pdata.get("data", []):
                                cap = ph.get("name", "") or ""
                                for url_hash in _DL_REGEX.findall(cap):
                                    found.append((url_hash, cap, alb_name))
                            p_url = pdata.get("paging", {}).get("next")
                        except Exception:
                            break
                    return found

            for album_items in await asyncio.gather(*(fetch_album(a) for a in albums)):
                items.extend(album_items)

        return items

    @classmethod
    async def _heal_facebook_links(
        cls, hlog: logging.Logger
    ) -> tuple[set[str], int, list[str]]:
        fb_hashes: set[str] = set()
        healed = 0
        unmatched: list[str] = []

        async with pg_manager.get_session() as session:
            res_chan = await session.execute(
                select(PublicationChannel).where(
                    PublicationChannel.platform == "facebook",
                    PublicationChannel.is_active.is_(True),
                )
            )
            chan = res_chan.scalars().first()
            if not chan or not chan.config or not chan.config.get("page_access_token"):
                hlog.info("Canal de Facebook inactivo o sin token; se omite auditoría FB.")
                return fb_hashes, 0, []

            token = str(chan.config["page_access_token"])
            page_id = str(chan.target_id)

            res_books = await session.execute(select(Book))
            books = list(res_books.scalars().all())
            books_by_short = {b.short_link: b for b in books if b.short_link}

            res_maps = await session.execute(
                text("SELECT hash FROM url_mappings WHERE is_valid = true;")
            )
            known_maps = {row[0] for row in res_maps.fetchall()}

            fb_items = await cls._fetch_facebook_items(token, page_id, hlog)
            seen_orphans: set[str] = set()

            for url_hash, caption, alb_name in fb_items:
                fb_hashes.add(url_hash)
                if url_hash in books_by_short or url_hash in known_maps or url_hash in seen_orphans:
                    continue
                seen_orphans.add(url_hash)

                matched = _match_book_for_caption(caption, books, extra_title=alb_name)
                if matched and matched.filepath and os.path.exists(matched.filepath):
                    await session.execute(
                        text("""
                            INSERT INTO url_mappings (hash, url, book_title, series_name, volume_number, is_valid)
                            VALUES (:hash, :url, :title, :series, :volume, true)
                            ON CONFLICT (hash) DO UPDATE SET
                                url = EXCLUDED.url,
                                book_title = EXCLUDED.book_title,
                                is_valid = true;
                        """),
                        {
                            "hash": url_hash,
                            "url": matched.filepath,
                            "title": matched.title,
                            "series": matched.series_spanish or matched.series_english or "",
                            "volume": str(matched.volume) if matched.volume is not None else "",
                        },
                    )
                    known_maps.add(url_hash)
                    healed += 1
                    hlog.info(
                        f"Auto-curado hash FB '{url_hash}' -> {matched.title} (Vol {matched.volume})"
                    )
                else:
                    unmatched.append(url_hash)
                    first_line = (caption.strip().split("\n")[0] if caption else "")[:60]
                    hlog.warning(f"Hash FB huérfano sin match: '{url_hash}' | {first_line}")

            await session.commit()

        return fb_hashes, healed, unmatched

    @classmethod
    async def _verify_http_endpoints(
        cls, extra_hashes: set[str], hlog: logging.Logger
    ) -> tuple[int, list[tuple[str, str]]]:
        async with pg_manager.get_session() as session:
            res_books = await session.execute(select(Book.short_link))
            book_hashes = {r[0] for r in res_books.fetchall() if r[0]}
            res_maps = await session.execute(
                text("SELECT hash FROM url_mappings WHERE is_valid = true;")
            )
            map_hashes = {r[0] for r in res_maps.fetchall()}

        all_hashes = book_hashes | map_hashes | extra_hashes
        if not all_hashes:
            return 0, []

        port = getattr(config, "PORT", 8000) or 8000
        base_url = f"http://127.0.0.1:{port}/dl"
        sem = asyncio.Semaphore(20)
        failed: list[tuple[str, str]] = []

        async with httpx.AsyncClient(timeout=10.0) as client:
            async def check_one(url_hash: str) -> None:
                async with sem:
                    try:
                        async with client.stream("GET", f"{base_url}/{url_hash}") as resp:
                            if resp.status_code != 200:
                                failed.append((url_hash, f"HTTP {resp.status_code}"))
                    except Exception as exc:
                        failed.append((url_hash, str(exc)))

            await asyncio.gather(*(check_one(h) for h in all_hashes))

        for url_hash, reason in failed:
            hlog.error(f"Fallo verificación HTTP para '{url_hash}': {reason}")

        return len(all_hashes), failed

    @classmethod
    async def run_full_check(cls, bot=None, trigger: str = "scheduled") -> dict[str, Any]:
        """Ejecuta auditoría y auto-curación completa de DB, Facebook y endpoints HTTP."""
        if cls._lock.locked():
            logger.info("LinkHealthService ya está en ejecución; se omite invocación duplicada.")
            return {"status": "skipped", "reason": "already_running"}

        async with cls._lock:
            hlog = _get_health_logger()
            started_at = datetime.now()
            hlog.info(f"=== Iniciando auditoría de enlaces (trigger={trigger}) ===")

            db_stats = await cls._repair_database_paths(hlog)
            fb_hashes, fb_healed, fb_unmatched = await cls._heal_facebook_links(hlog)
            total_checked, http_failed = await cls._verify_http_endpoints(fb_hashes, hlog)

            elapsed = (datetime.now() - started_at).total_seconds()
            summary: dict[str, Any] = {
                "status": "ok" if not http_failed else "degraded",
                "trigger": trigger,
                "elapsed_seconds": round(elapsed, 2),
                "total_checked": total_checked,
                "http_ok": total_checked - len(http_failed),
                "http_failed_count": len(http_failed),
                "http_failed": http_failed[:20],
                "fb_hashes_found": len(fb_hashes),
                "fb_healed": fb_healed,
                "fb_unmatched": fb_unmatched[:20],
                **db_stats,
            }

            hlog.info(
                f"=== Auditoría finalizada en {elapsed:.1f}s | "
                f"Verificados={total_checked}, OK={summary['http_ok']}, Fallidos={len(http_failed)} | "
                f"Reparados(books={db_stats['books_fixed']}, maps={db_stats['maps_fixed']}, fb={fb_healed}) ==="
            )

            has_changes = (
                db_stats["books_fixed"] > 0
                or db_stats["maps_fixed"] > 0
                or fb_healed > 0
                or len(http_failed) > 0
            )
            if bot and has_changes:
                await cls._notify_admins(bot, summary)

            return summary

    @classmethod
    async def _notify_admins(cls, bot, summary: dict[str, Any]) -> None:
        status_icon = "✅" if summary["http_failed_count"] == 0 else "⚠️"
        msg = (
            f"{status_icon} <b>Auditoría Automática de Enlaces</b> (<i>{summary['trigger']}</i>)\n\n"
            f"🔗 <b>Verificados HTTP:</b> {summary['http_ok']} / {summary['total_checked']} OK\n"
            f"🛠️ <b>Auto-reparados:</b> {summary['books_fixed']} libros, "
            f"{summary['maps_fixed']} mappings, {summary['fb_healed']} enlaces FB\n"
        )
        if summary["http_failed_count"] > 0:
            failed_list = ", ".join(h for h, _ in summary["http_failed"][:5])
            msg += f"❌ <b>Fallidos ({summary['http_failed_count']}):</b> <code>{failed_list}</code>\n"
        msg += f"📄 Log: <code>logs/link_health.log</code> ({summary['elapsed_seconds']}s)"

        for admin_id in config.status_notification_users:
            try:
                await bot.send_message(chat_id=admin_id, text=msg, parse_mode="HTML")
            except Exception as exc:
                logger.error(f"Error notificando auditoría de enlaces a {admin_id}: {exc}")
