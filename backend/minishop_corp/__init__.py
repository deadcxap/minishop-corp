"""Minishop Plugin API v1 entry point."""

from pathlib import Path

from aiohttp import web
from bot.plugins.extensions import ExtensionContributions
from bot.plugins.spec import WEB_SCOPE_WEBAPP, Plugin, PluginContext, WorkerTaskSpec

from .api import setup_routes
from .integration.admin_users import with_admin_users
from .integration.broadcasts import setup_broadcast_web, setup_broadcasts
from .integration.migrations import Migration, migrations
from .integration.views import view_policy
from .integration.worker import run_operations, run_reconciliation_task, setup_resume_listener

__version__ = "1.1.5"


class CorporatePlugin(Plugin):
    name = "minishop-corp"
    version = __version__
    plugin_api_min_version = 1
    plugin_api_max_version = 1

    def setup(self, ctx: PluginContext) -> None:
        setup_broadcasts(ctx)
        setup_resume_listener(ctx)

    def migrations(self) -> list[Migration]:
        return migrations()

    def extensions(self, ctx: PluginContext) -> ExtensionContributions:
        return with_admin_users(ExtensionContributions(view_policy=view_policy), ctx)

    def setup_web(self, ctx: PluginContext, app: web.Application, *, scope: str) -> None:
        if scope == WEB_SCOPE_WEBAPP:
            setup_broadcast_web(ctx, app)
            setup_routes(app)

    def locales_dir(self) -> Path:
        packaged = Path(__file__).parent / "locales"
        # Wheels include resources beside the module; editable and signed packages
        # keep the same source dictionaries at the repository/archive root.
        return packaged if packaged.is_dir() else Path(__file__).parents[2] / "locales"

    def worker_tasks(self, ctx: PluginContext) -> list[WorkerTaskSpec]:
        return [
            WorkerTaskSpec(name="minishop-corp.operations", factory=run_operations),
            WorkerTaskSpec(name="minishop-corp.reconciliation", factory=run_reconciliation_task),
        ]


plugin = CorporatePlugin()
