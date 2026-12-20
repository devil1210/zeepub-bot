# core/bot.py

import asyncio
import logging

from telegram import Update
from telegram.ext import (
    Application,
    ApplicationBuilder,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)
from telegram.request import HTTPXRequest

from config.config_settings import config
from core.bot_initializer import BotInitializer
from core.error_handler import ErrorHandler
from core.session_manager import session_manager
from handlers.commands.manager import HandlerManagerV6
from plugins.plugin_manager import PluginManager
from utils.metrics import metrics

logger = logging.getLogger(__name__)


class ZeePubApplication(Application):
    """Subclase de Application para permitir atributos personalizados."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.plugin_manager = None


class ZeePubBot:
    """Clase principal del bot."""

    def __init__(self):
        token = config.TELEGRAM_TOKEN
        self._initialized = False  # Track successful initialization

        # Inicializar la aplicación con config de red optimizada pero segura
        # El default de 5s connect provoca Timeouts en redes lentas/VPN
        # Aumentamos el pool size para evitar PoolTimeout en bots con mucha carga
        trequest = HTTPXRequest(
            connection_pool_size=100,  # Aumentado de 20 -> 100
            connect_timeout=30.0,  # Aumentado de default 5.0s -> 30.0s
            read_timeout=30.0,
            write_timeout=30.0,
            pool_timeout=30.0,
        )

        self.app = (
            ApplicationBuilder()
            .application_class(ZeePubApplication)
            .token(token)
            .request(trequest)
            .build()
        )

        self.plugin_manager = PluginManager()

        # Usar nuevo ErrorHandler
        self.app.add_error_handler(ErrorHandler.handle_error)

        # attach plugin manager to app so handlers can access it
        self.app.plugin_manager = self.plugin_manager

        # Metrics Middleware (Group -1 to run first)
        self.app.add_handler(TypeHandler(Update, self._metrics_middleware), group=-1)

        # --- INICIO REFACTOR v6.0 (Unified & Interactive) ---
        self.handler_manager_v6 = HandlerManagerV6(self.app)
        self.handler_manager_v6.register()
        # --- FIN REFACTOR v6.0 ---

        # Mensajes de texto movidos a initialize() para evitar conflictos con plugins

        # JSON Upload Handler (Deprecated or moved to plugins/v4)
        # from handlers.message_handlers import handle_donation_proof, handle_json_upload
        # self.app.add_handler(MessageHandler(filters.Document.MimeType("application/json"), handle_json_upload))
        # self.app.add_handler(MessageHandler(filters.PHOTO | filters.Document.ALL, handle_donation_proof))

        try:
            from handlers.epub_upload_handler import setup_upload_handlers

            setup_upload_handlers(self.app)
            logger.info("EPUB upload handler registered successfully")
        except Exception as e:
            logger.error(f"Error registering EPUB upload handler: {e}")

        # Chat Discovery Handler
        try:
            from handlers.chat_discovery_handler import chat_discovery_handler

            # MY_CHAT_MEMBER: Cambios de status del bot
            self.app.add_handler(
                MessageHandler(
                    filters.StatusUpdate.CHAT_CREATED
                    | filters.StatusUpdate.NEW_CHAT_MEMBERS
                    | filters.StatusUpdate.LEFT_CHAT_MEMBER,
                    chat_discovery_handler,
                ),
                group=20,
            )
            # Escuchar mensajes en grupos/canales también (si es admin y ve mensajes)
            # Usamos un filtro light para no procesar todo el texto aquí, mejor TypeHandler de Update
            # Pero MessageHandler con filtro de chat type es suficiente
            self.app.add_handler(
                MessageHandler(
                    (filters.ChatType.GROUPS | filters.ChatType.CHANNEL)
                    & ~filters.COMMAND,
                    chat_discovery_handler,
                ),
                group=20,  # Grupo bajo prioridad, solo escucha
            )

            # Chat Member Updated (cuando cambian permisos del bot)
            from telegram.ext import ChatMemberHandler

            self.app.add_handler(
                ChatMemberHandler(
                    chat_discovery_handler, ChatMemberHandler.MY_CHAT_MEMBER
                ),
                group=20,
            )

            logger.info("Chat discovery handlers registered")
        except Exception as e:
            logger.error(f"Error registering chat discovery: {e}")

        # HTML Widgets (Bot API 10.4) Interaction Handler (solo Dev)
        if config.ENABLE_WIDGET_CAROUSEL:
            try:
                from handlers.widget_handlers import handle_widget_interaction

                self.app.add_handler(
                    TypeHandler(Update, handle_widget_interaction), group=10
                )
                logger.info("Telegram HTML Widget handler registered")
            except Exception as e:
                logger.warning(f"Aviso al registrar handler de widgets: {e}")

    def start(self):
        """Arranca el bot en polling (bloqueante, modo legacy)."""
        logger.info("Bot iniciado, entrando en polling...")

        # Run initialization in background before starting polling
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)

        loop.run_until_complete(self.initialize())
        allowed_types = list(Update.ALL_TYPES)
        if config.ENABLE_WIDGET_CAROUSEL and "widget_query" not in allowed_types:
            allowed_types.append("widget_query")
        self.app.run_polling(allowed_updates=allowed_types)
        loop.run_until_complete(session_manager.close())

    async def initialize(self):
        """Inicializa la aplicación (para uso con API)."""
        # 0. Inicializar Base de Datos primero (PostgreSQL)
        from core.schema_orchestrator import schema_orchestrator

        try:
            # Initialize Postgres Schema (Orchestrator)
            await schema_orchestrator.initialize_schema()
        except Exception as e:
            logger.error(f"Error inicializando base de datos Postgres: {e}")
            # Continuamos, pero es probable que fallen cosas después

        max_retries = 5
        retry_delay = 5
        bot_initialized = False
        for attempt in range(max_retries):
            try:
                logger.info(
                    f"Intentando inicializar bot (intento {attempt + 1}/{max_retries})..."
                )
                await self.app.initialize()

                # Verify bot is actually ready by accessing bot.id
                try:
                    _ = self.app.bot.id
                    logger.info(
                        f"Bot inicializado exitosamente (ID: {self.app.bot.id})."
                    )
                    bot_initialized = True
                    break
                except RuntimeError as e:
                    if "not properly initialized" in str(e):
                        logger.warning(
                            "Bot marcado como initialized pero ExtBot no está listo. Reintentando..."
                        )
                        # Force a new initialization attempt
                        await asyncio.sleep(retry_delay)
                        continue
                    raise

            except Exception as e:
                # Check if it's already initialized (happens on retry)
                if "already initialized" in str(e).lower():
                    logger.info(
                        "Bot ya estaba marcado como inicializado, verificando estado..."
                    )
                    # Try to access bot.id to verify it's really ready
                    try:
                        _ = self.app.bot.id
                        logger.info(
                            f"Bot verificado correctamente (ID: {self.app.bot.id})."
                        )
                        bot_initialized = True
                        break
                    except RuntimeError:
                        logger.warning(
                            "Bot marcado como initialized pero ExtBot no está listo. Continuando con error original..."
                        )
                        # Can't reinitialize, but bot isn't ready

                if attempt < max_retries - 1:
                    wait = retry_delay * (attempt + 1)
                    logger.warning(
                        f"Fallo en initialize (intento {attempt + 1}): {e}. Reintentando en {wait}s..."
                    )
                    await asyncio.sleep(wait)
                else:
                    logger.error(
                        f"Error crítico: No se pudo inicializar el bot tras {max_retries} intentos: {e}"
                    )
                    self._initialized = False
                    return

        if not bot_initialized:
            logger.error("Bot no se pudo inicializar correctamente")
            self._initialized = False
            return

        self._initialized = True

        # Initialize plugins explicitely to ensure they are loaded
        try:
            await self.plugin_manager.initialize(self.app)
        except Exception as e:
            logger.error(f"CRITICAL: Error initializing plugins: {e}", exc_info=True)
            # Safe Mode: Register emergency update handler
            try:
                from telegram.ext import CommandHandler

                async def emergency_update_handler(update, context):
                    uid = update.effective_user.id
                    if uid not in config.ADMIN_USERS:
                        return

                    await context.bot.send_message(
                        chat_id=update.effective_chat.id,
                        text="⚠️ <b>MODO SEGURO ACTIVADO</b>\n\nEl sistema de plugins falló al iniciar. Intentando actualización de emergencia...",
                        parse_mode="HTML",
                    )

                    try:
                        from services.maintenance_service import (
                            trigger_watchtower_update,
                        )

                        success, msg = await trigger_watchtower_update()
                        await context.bot.send_message(
                            chat_id=update.effective_chat.id,
                            text=msg,
                            parse_mode="HTML",
                        )
                    except Exception as ex:
                        await context.bot.send_message(
                            chat_id=update.effective_chat.id,
                            text=f"❌ Error crítico en update: {ex}",
                        )

                self.app.add_handler(
                    CommandHandler("update_system", emergency_update_handler)
                )

                # Notify admins of Safe Mode
                for admin_id in config.status_notification_users:
                    try:
                        await self.app.bot.send_message(
                            chat_id=admin_id,
                            text=f"🚨 <b>ALERTA CRÍTICA</b>\nEl bot inició en <b>MODO SEGURO</b> debido a un error en los plugins:\n\n<pre>{e!s}</pre>\n\nUsa /update_system para intentar reparar.",
                            parse_mode="HTML",
                        )
                    except Exception as ex:
                        logger.warning(
                            f"Could not notify admin {admin_id} of safe mode: {ex}"
                        )
            except Exception as e2:
                logger.error(f"FATAL: Could not register emergency handler: {e2}")

        # Legacy Sync Engine disabled to minimize requests.
        # OptimizedSyncEngine is now used instead (triggered or long-interval).
        # from core.sync_engine import sync_engine
        # await sync_engine.start()

        # El manejo de mensajes de texto ahora se realiza vía HandlerManagerV4
        # para asegurar compatibilidad con la arquitectura v4.0.

    async def start_async(self):
        """Inicia el bot y el polling de forma asíncrona (para uso con API)."""
        await self.app.start()

        # Robust polling start with retries for NetworkError
        max_retries = 3
        for attempt in range(max_retries):
            try:
                logger.info(
                    f"Iniciando polling (intento {attempt + 1}/{max_retries})..."
                )
                allowed_types = list(Update.ALL_TYPES)
                if config.ENABLE_WIDGET_CAROUSEL and "widget_query" not in allowed_types:
                    allowed_types.append("widget_query")
                await self.app.updater.start_polling(allowed_updates=allowed_types)
                logger.info("Bot iniciado en modo asíncrono (API).")
                break
            except Exception as e:
                if attempt < max_retries - 1:
                    wait = 5 * (attempt + 1)
                    logger.warning(
                        f"Error iniciando polling: {e}. Reintentando en {wait}s..."
                    )
                    await asyncio.sleep(wait)
                else:
                    logger.error(
                        f"No se pudo iniciar polling tras {max_retries} intentos: {e}"
                    )
                    raise

        # Inicializar schedulers y updates usando BotInitializer
        await BotInitializer.initialize_schedulers(self.app)
        await BotInitializer.check_update_state(self.app.bot)
        await BotInitializer.register_bot_commands(self.app.bot)

        # Configurar el botón de menú de Telegram en modo estándar (Default / Menú de comandos)
        try:
            from telegram import MenuButtonDefault

            await self.app.bot.set_chat_menu_button(menu_button=MenuButtonDefault())
            logger.info(
                "Menu Button de Telegram configurado en modo estándar (Default)."
            )
        except Exception as e:
            logger.error(f"Error configurando el Menu Button del bot: {e}")

    async def stop_async(self):
        """Detiene el bot de forma asíncrona."""
        if self.app.updater:
            await self.app.updater.stop()
        await self.app.stop()
        await self.app.shutdown()
        await session_manager.close()
        logger.info("Bot detenido (API).")

    async def _metrics_middleware(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ):
        """Middleware para recolectar métricas básicas."""
        if (
            update.message
            and update.message.text
            and update.message.text.startswith("/")
        ):
            try:
                cmd = update.message.text.split()[0].split("@")[0]
                metrics.inc_command(cmd)
            except Exception as e:
                logger.debug(f"Error in metrics middleware: {e}")
