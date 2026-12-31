"""
Main API v1 router — assembles all sub-routers.
"""

from fastapi import APIRouter

from app.api.v1 import arrays, volumes, hosts, alerts, analytics, scheduler, settings, chat, backup, lifecycle, replication, quotas, object_storage, san
from app.api.v1 import arrays, volumes, hosts, alerts, analytics, scheduler, settings, chat, backup, lifecycle, replication, quotas, object_storage, inventory_health
from app.api.v1 import arrays, volumes, hosts, alerts, analytics, scheduler, settings, chat, backup, lifecycle, replication, quotas, object_storage, paths

router = APIRouter()

router.include_router(arrays.router)
router.include_router(volumes.router)
router.include_router(hosts.router)
router.include_router(alerts.router)
router.include_router(analytics.router)
router.include_router(scheduler.router)
router.include_router(settings.router)
router.include_router(chat.router)
router.include_router(backup.router)
router.include_router(lifecycle.router)
router.include_router(replication.router)
router.include_router(quotas.router)
router.include_router(object_storage.router)
router.include_router(san.router)
router.include_router(inventory_health.router)
router.include_router(paths.router)
