# handlers/commands/callbacks_handler.py
"""
Manejador centralizado de Callback Queries para Telegram (ZeePub v3.6+).
Coordina la navegación por el catálogo y delega operaciones a submódulos especializados.
"""

import logging

from telegram import Update
from telegram.ext import ContextTypes

from core.state_manager import state_manager
from handlers.commands.admin_callbacks import handle_admin_callback
from handlers.commands.base_handler import BaseCommandHandler
from handlers.commands.download_callbacks import handle_download_callback
from handlers.commands.publish_callbacks import handle_publish_callback
from services.library_ui_service import (
    build_book_rich_blocks,
    cancel_nav_timer,
    ejecutar_busqueda_local,
    is_nav_expired,
    mostrar_autores_local,
    mostrar_ayuda,
    mostrar_detalles_libro,
    mostrar_donaciones,
    mostrar_generos,
    mostrar_libros,
    mostrar_menu_principal,
    mostrar_reglas,
    mostrar_resultados_locales,
    mostrar_series,
    mostrar_volumenes_local,
    pedir_termino_busqueda,
)
from services.rich_message_service import RichMessageService
from utils.helpers import get_thread_id

logger = logging.getLogger(__name__)


class CallbackHandlerV6(BaseCommandHandler):
    """Manejador unificado de navegación por botones y callbacks de Telegram."""

    async def handle(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        if not query:
            return

        data = query.data
        uid = update.effective_user.id
        st = state_manager.get_user_state(uid)
        msg_id = query.message.message_id if query.message else None
        chat_id = update.effective_chat.id
        is_downloaded_msg = bool(msg_id and msg_id in st.get("downloaded_msgs", set()))

        # Si el usuario interactúa desde un mensaje que contiene un libro descargado,
        # limpiamos sus botones de navegación para preservarlo intacto en el chat.
        if is_downloaded_msg:
            down_data = st.get("libros_downloaded", {}).pop(msg_id, {})
            dl_libro = down_data.get("libro") or {}
            dl_files = down_data.get("files")
            if dl_libro:
                clean_blocks = build_book_rich_blocks(
                    dl_libro,
                    has_cover=bool(dl_files and "tomozaki_cover" in dl_files),
                    include_download=True,
                    volume_buttons=None,
                    show_nav_buttons=False,
                )
                try:
                    await RichMessageService.edit_rich_message(
                        chat_id=chat_id,
                        message_id=msg_id,
                        blocks=clean_blocks,
                        files=dl_files if dl_files else None,
                    )
                except Exception as e:
                    logger.warning(
                        f"Error limpiando botones de mensaje descargado: {e}"
                    )
            st["downloaded_msgs"].discard(msg_id)

            if data in ("noop", "salir", "cerrar", "cerrar_mensaje"):
                try:
                    await query.answer("¡Lectura guardada! 📚", show_alert=False)
                except Exception:
                    pass
                return

        # 1. Responder callback
        try:
            await query.answer()
        except Exception:
            pass

        if data == "noop":
            return

        # Expiración por inactividad (10 minutos)
        if is_nav_expired(chat_id, msg_id):
            if data in (
                "main_menu",
                "volver_menu",
                "nav_back",
                "volver",
                "salir",
                "cerrar_mensaje",
            ) or data.startswith("nav_local|"):
                try:
                    await query.answer(
                        "⚠️ Los botones de navegación han expirado por inactividad (10 min). Usa /start o /menu para abrir uno nuevo.",
                        show_alert=True,
                    )
                except Exception:
                    pass
                return

        try:
            # 0. Salir / Cerrar Mensaje
            if data in ("salir", "cerrar_mensaje", "cerrar"):
                cancel_nav_timer(chat_id, msg_id)
                if not is_downloaded_msg and query.message:
                    try:
                        await query.message.delete()
                    except Exception:
                        pass
                try:
                    await query.answer("Navegación cerrada. 👋", show_alert=False)
                except Exception:
                    pass
                return

            # Delegar a submódulos especializados
            if await handle_admin_callback(update, context, data):
                return

            if await handle_download_callback(update, context, data):
                return

            if await handle_publish_callback(update, context, data):
                return

            # 1. Menú Principal
            if data in ("main_menu", "volver_menu"):
                await mostrar_menu_principal(
                    update, context, force_new=is_downloaded_msg
                )

            # 2. Historial de Navegación Atrás
            elif data in ("nav_back", "volver", "volver_ultima"):
                historial = st.get("historial", [])
                if historial:
                    prev_state = historial.pop()
                    view_type = prev_state[0]
                    if view_type == "search_results":
                        search_q = (
                            prev_state[1]
                            if len(prev_state) > 1
                            else st.get("last_search_query", "")
                        )
                        if search_q:
                            await ejecutar_busqueda_local(
                                update,
                                context,
                                query=search_q,
                                force_new=is_downloaded_msg,
                            )
                        else:
                            await mostrar_menu_principal(
                                update, context, force_new=is_downloaded_msg
                            )
                    elif view_type == "series_list":
                        _, orig_t, f_val, pg = prev_state
                        await mostrar_series(
                            update,
                            context,
                            origin_type=orig_t,
                            filter_val=f_val,
                            page=pg or 1,
                            force_new=is_downloaded_msg,
                        )
                    elif view_type == "genres":
                        await mostrar_generos(
                            update, context, force_new=is_downloaded_msg
                        )
                    elif view_type == "authors":
                        pg = prev_state[1] if len(prev_state) > 1 else 1
                        await mostrar_autores_local(
                            update, context, page=pg, force_new=is_downloaded_msg
                        )
                    elif view_type == "volumes_local":
                        series_h = prev_state[1] if len(prev_state) > 1 else None
                        if series_h:
                            await mostrar_volumenes_local(
                                update,
                                context,
                                series_hash=str(series_h),
                                force_new=is_downloaded_msg,
                            )
                        else:
                            await mostrar_menu_principal(
                                update, context, force_new=is_downloaded_msg
                            )
                    elif view_type == "main":
                        await mostrar_menu_principal(
                            update, context, force_new=is_downloaded_msg
                        )
                    else:
                        await mostrar_series(
                            update,
                            context,
                            origin_type="all_series",
                            page=1,
                            force_new=is_downloaded_msg,
                        )
                else:
                    # Fallback inteligente si el historial está vacío
                    if st.get("last_search_query"):
                        await ejecutar_busqueda_local(
                            update,
                            context,
                            query=st["last_search_query"],
                            force_new=is_downloaded_msg,
                        )
                    elif st.get("origin_type"):
                        await mostrar_series(
                            update,
                            context,
                            origin_type=st.get("origin_type", "all_series"),
                            filter_val=st.get("filter_val"),
                            page=st.get("current_page", 1),
                            force_new=is_downloaded_msg,
                        )
                    elif st.get("prev_view_local") == "genres":
                        await mostrar_generos(
                            update, context, force_new=is_downloaded_msg
                        )
                    elif st.get("prev_view_local") == "authors":
                        await mostrar_autores_local(
                            update,
                            context,
                            page=st.get("current_page_b", 1),
                            force_new=is_downloaded_msg,
                        )
                    else:
                        await mostrar_menu_principal(
                            update, context, force_new=is_downloaded_msg
                        )

            # 3. Categorías de Navegación
            elif data.startswith("nav_local|"):
                st.setdefault("historial", []).append(("main",))
                category = data.split("|")[1]
                if category == "all_series":
                    await mostrar_series(
                        update,
                        context,
                        origin_type="all_series",
                        page=1,
                        force_new=is_downloaded_msg,
                    )
                elif category == "newest":
                    await mostrar_series(
                        update,
                        context,
                        origin_type="newest",
                        page=1,
                        force_new=is_downloaded_msg,
                    )
                elif category == "genres":
                    await mostrar_generos(update, context, force_new=is_downloaded_msg)
                elif category == "authors":
                    await mostrar_autores_local(
                        update, context, page=1, force_new=is_downloaded_msg
                    )
                elif category in ("help", "ayuda"):
                    await mostrar_ayuda(update, context, force_new=is_downloaded_msg)
                elif category in ("donations", "donar", "vip"):
                    await mostrar_donaciones(
                        update, context, force_new=is_downloaded_msg
                    )
                elif category in ("rules", "reglas"):
                    await mostrar_reglas(update, context, force_new=is_downloaded_msg)

            # 4. Filtro por Género
            elif data.startswith("gen|"):
                st.setdefault("historial", []).append(("genres",))
                genre_name = data.split("|")[1]
                await mostrar_series(
                    update, context, origin_type="genre", filter_val=genre_name, page=1
                )

            # 5. Filtro por Autor
            elif data.startswith("aut|"):
                st.setdefault("historial", []).append(
                    ("authors", st.get("current_page_b", 1))
                )
                author_name = data.split("|")[1]
                await mostrar_series(
                    update,
                    context,
                    origin_type="author",
                    filter_val=author_name,
                    page=1,
                )

            # 6. Paginador de Series
            elif data.startswith("nav_p|"):
                parts = data.split("|")
                if len(parts) >= 4:
                    origin_type = parts[1]
                    filter_val = parts[2] if parts[2] else None
                    page = int(parts[3]) if parts[3].isdigit() else 1
                elif len(parts) == 3:
                    origin_type = parts[1]
                    filter_val = None
                    page = int(parts[2]) if parts[2].isdigit() else 1
                else:
                    origin_type = "all_series"
                    filter_val = None
                    page = 1
                await mostrar_series(
                    update,
                    context,
                    origin_type=origin_type,
                    filter_val=filter_val,
                    page=page,
                )

            # 6.1 Paginador de Autores
            elif data.startswith("nav_aut|") or data.startswith("nav_au|"):
                parts = data.split("|")
                page = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 1
                await mostrar_autores_local(update, context, page=page)

            # 6.2 Paginador de Libros
            elif data.startswith("nav_b|"):
                parts = data.split("|")
                if len(parts) >= 4:
                    origin_type = parts[1]
                    filter_val = parts[2] if parts[2] else None
                    page = int(parts[3]) if parts[3].isdigit() else 1
                elif len(parts) == 3:
                    origin_type = parts[1]
                    filter_val = None
                    page = int(parts[2]) if parts[2].isdigit() else 1
                else:
                    origin_type = "recent"
                    filter_val = None
                    page = 1
                await mostrar_libros(
                    update,
                    context,
                    origin_type=origin_type,
                    filter_val=filter_val,
                    page=page,
                )

            # 6.3 Mostrar Serie Post-Descarga
            elif data.startswith("show_series|"):
                s_hash = data.split("|")[1]
                await mostrar_volumenes_local(update, context, series_hash=str(s_hash))

            # 6.4 Volver a Información del Libro
            elif data.startswith("info_libro|"):
                b_key = data.split("|")[1]
                await mostrar_detalles_libro(update, context, b_key)

            # 7. Selección de Serie / Colección
            elif (
                data.startswith("col|")
                or data.startswith("local_series|")
                or data.startswith("ser|")
            ):
                raw_val = data.split("|")[1]
                series_hash = None

                # 1. Si es un hash directo
                if not raw_val.isdigit() or len(raw_val) > 6:
                    series_hash = raw_val

                # 2. Si es índice, buscar en state de usuario o compartido
                if not series_hash:
                    series_hash = state_manager.get_series_by_key(raw_val, uid)
                    if not series_hash and raw_val.isdigit():
                        try:
                            series_hash = state_manager.get_series_by_key(
                                int(raw_val), uid
                            )
                        except Exception:
                            pass

                # 3. Fallback en colecciones href
                if not series_hash and raw_val.isdigit():
                    idx = int(raw_val)
                    if "colecciones" in st and idx in st["colecciones"]:
                        href = st["colecciones"][idx].get("href", "")
                        if href.startswith("local_series|"):
                            series_hash = href.replace("local_series|", "")

                if not series_hash:
                    series_hash = raw_val

                if series_hash:
                    # Guardar vista actual en el historial antes de navegar a la serie
                    curr_view = st.get("current_view")
                    if "historial" not in st or not isinstance(st["historial"], list):
                        st["historial"] = []

                    if curr_view == "search_results":
                        st["historial"].append(
                            ("search_results", st.get("last_search_query", ""))
                        )
                    elif curr_view == "series_list":
                        st["historial"].append(
                            (
                                "series_list",
                                st.get("origin_type", "all_series"),
                                st.get("filter_val"),
                                st.get("current_page", 1),
                            )
                        )
                    elif curr_view == "genres":
                        st["historial"].append(("genres",))
                    elif curr_view == "authors":
                        st["historial"].append(("authors", st.get("current_page_b", 1)))
                    elif curr_view == "main":
                        st["historial"].append(("main",))

                    await mostrar_volumenes_local(update, context, str(series_hash))
                else:
                    await query.answer("⚠️ Serie no encontrada.", show_alert=True)

            # 8. Selección de Libro Individual
            elif data.startswith("lib|"):
                key = data.split("|")[1]
                curr_view = st.get("current_view")
                if curr_view == "volumes_local" and st.get("current_series_hash"):
                    st.setdefault("historial", []).append(
                        ("volumes_local", st.get("current_series_hash"))
                    )
                elif curr_view == "search_results":
                    st.setdefault("historial", []).append(
                        ("search_results", st.get("last_search_query", ""))
                    )
                await mostrar_detalles_libro(update, context, key)

            # 8.2 Despliegue de Carrusel Interactivo en HTML Widget (Bot API 10.4)
            elif data.startswith("widget_series|"):
                from config.config_settings import config

                if not config.ENABLE_WIDGET_CAROUSEL:
                    await query.answer(
                        "ℹ️ Esta función solo está disponible en el entorno de pruebas."
                    )
                    return
                s_hash = data.split("|")[1]
                from services.library_ui_service import mostrar_volumenes_widget

                await mostrar_volumenes_widget(update, context, s_hash)

            # 9. Cambio de Volumen en Serie (Carrusel Interactivo)
            elif data.startswith("sel_vol|"):
                key = data.split("|")[1]
                series_h = st.get("current_series_hash")
                if not series_h and key in st.get("libros", {}):
                    series_h = st["libros"][key].get("series_hash")
                if not series_h:
                    book_data = state_manager.get_book_by_key(key)
                    if book_data:
                        series_h = book_data.get("series_hash")
                if not series_h:
                    from handlers.commands.publish_callbacks import _resolve_libro

                    resolved_b = await _resolve_libro(st, key)
                    if resolved_b:
                        series_h = resolved_b.get("series_hash")

                if series_h:
                    await mostrar_volumenes_local(
                        update, context, series_hash=str(series_h), selected_key=key
                    )
                else:
                    await mostrar_detalles_libro(update, context, key)

            # 9.1 Paginación del Carrusel de Volúmenes
            elif data.startswith("vol_page|"):
                parts = data.split("|")
                s_hash = parts[1]
                target_page = int(parts[2])
                st["vol_page"] = target_page
                await mostrar_volumenes_local(
                    update, context, series_hash=s_hash, selected_key=None
                )

            # 10. Toggle de Sinopsis
            elif data.startswith("tog_syn|"):
                key = data.split("|")[1]
                is_expanded = st.get("synopsis_expanded", False)
                st["synopsis_expanded"] = not is_expanded
                await mostrar_detalles_libro(update, context, key)

            # 11. Subir Nivel / Volver a Vista Previa
            elif data == "subir_nivel":
                prev_view = st.get("prev_view_local", "main")
                if prev_view == "search_results" and st.get("last_search_query"):
                    await ejecutar_busqueda_local(
                        update, context, query=st["last_search_query"]
                    )
                elif prev_view == "genres":
                    await mostrar_generos(update, context)
                elif prev_view == "authors":
                    await mostrar_autores_local(
                        update, context, page=st.get("current_page_b", 1)
                    )
                else:
                    await mostrar_menu_principal(update, context)

            # 12. Búsqueda
            elif data in ("buscar", "search_init"):
                await pedir_termino_busqueda(update, context, force_new=False)

            # 13. Idioma de Títulos del Catálogo
            elif data.startswith("set_title_lang|"):
                lang = data.split("|")[1]
                st["title_language"] = lang
                try:
                    from repositories.user_repository import user_repo

                    await user_repo.update_user_settings(
                        uid, {"titleLanguage": lang, "language_code": lang}
                    )
                except Exception as e:
                    logger.debug(f"Error persistiendo preferencia de idioma: {e}")

                lang_names = {
                    "english": "🇬🇧 Inglés Oficial",
                    "romaji": "🇯🇵 Romaji / Japonés",
                    "spanish": "🇪🇸 Español",
                }
                await query.answer(
                    f"✅ Preferencia guardada: {lang_names.get(lang, lang)}",
                    show_alert=True,
                )

                if st.get("current_view") == "series_list":
                    await mostrar_series(
                        update,
                        context,
                        origin_type=st.get("origin_type", "all_series"),
                        page=st.get("current_page", 1),
                    )
                else:
                    from handlers.commands.extra_commands_handler import (
                        ExtraCommandsHandler,
                    )

                    await ExtraCommandsHandler(context.application).handle_idioma(
                        update, context
                    )

            else:
                logger.info(f"Callback no manejado: {data}")

        except Exception as e:
            logger.error(f"Error procesando callback: {e}", exc_info=True)
            await query.answer(
                "❌ Error en la navegación del catálogo.", show_alert=True
            )
