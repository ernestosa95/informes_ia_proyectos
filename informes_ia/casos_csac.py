"""
Casos de soporte de un sitio para el informe de uso y soporte (uso_soporte.py).

Fuente: el proyecto "<sitio> / CSAC" de Asana (ej. "PAMI 2 / CSAC"), donde entran los
casos de la mesa de ayuda de ese cliente. Su gid se configura por sitio en el server
(tabla informes_contexto_hospital) y llega en la petición.

A diferencia de asana_client.obtener_tareas_asana (contexto libre para la IA del informe de
monitoreo), acá cada caso se CUENTA: hacen falta las fechas de alta y de cierre, y el título
y la descripción van recortados (los temas los agrupa la IA, las cifras el código).

Se excluyen los tickets automáticos de TecnoMonitor (misma firma que asana_client): el
informe cuenta pedidos de personas, no alertas.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from dateutil import parser

from .asana_client import _es_automatico, anonimizar
from .logging_utils import get_logger

log = get_logger(__name__)

MAX_DESCRIPCION = 400
OPT_FIELDS = ("name,notes,completed,created_at,completed_at,"
              "custom_fields.name,custom_fields.display_value,custom_fields.type")


class ErrorAsana(Exception):
    """No se pudieron leer los casos (token, red, proyecto inexistente)."""


def _local(valor: Any, zona: ZoneInfo) -> datetime | None:
    if not valor:
        return None
    try:
        dt = parser.parse(valor) if isinstance(valor, str) else valor
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(zona).replace(tzinfo=None)


def _categorias(t: dict[str, Any]) -> dict[str, str]:
    """Campos personalizados de tipo lista (tipo de caso, criticidad, plataforma...)."""
    salida = {}
    for cf in t.get("custom_fields") or []:
        if cf.get("type") in ("enum", "multi_enum") and cf.get("display_value"):
            salida[cf.get("name") or "campo"] = cf["display_value"]
    return salida


def caso_desde_tarea(t: dict[str, Any], zona: ZoneInfo, anonimizar_texto: bool = True) -> dict[str, Any]:
    limpiar = anonimizar if anonimizar_texto else (lambda x: x)
    descripcion = " ".join((t.get("notes") or "").split())
    if len(descripcion) > MAX_DESCRIPCION:
        descripcion = descripcion[:MAX_DESCRIPCION].rsplit(" ", 1)[0] + "…"
    return {
        "gid": t.get("gid"),
        "titulo": limpiar((t.get("name") or "").strip()),
        "descripcion": limpiar(descripcion),
        "categorias": _categorias(t),
        "creado": _local(t.get("created_at"), zona),
        "cerrado": _local(t.get("completed_at"), zona),
        "completado": bool(t.get("completed")),
    }


def casos_csac(
    token: str | None,
    project_gid: str,
    inicio: datetime,
    fin: datetime,
    zona_horaria: str = "America/Argentina/Buenos_Aires",
    anonimizar_texto: bool = True,
    tasks_api=None,
) -> list[dict[str, Any]]:
    """
    Casos creados en [inicio, fin) (hora local) del proyecto CSAC, sin los automáticos.
    Lanza ErrorAsana si no se pudo consultar: el informe no puede decir "0 casos" por un error.
    """
    if tasks_api is None:
        if not token:
            raise ErrorAsana("ASANA_ACCESS_TOKEN sin configurar")
        import asana
        cfg = asana.Configuration()
        cfg.access_token = token
        tasks_api = asana.TasksApi(asana.ApiClient(cfg))
    zona = ZoneInfo(zona_horaria)
    desde_utc = inicio.replace(tzinfo=zona).astimezone(timezone.utc)
    try:
        # completed_since: las abiertas más las cerradas desde el inicio. Un caso creado en el
        # período no pudo cerrarse antes, así que no se pierde ninguno.
        tareas = list(tasks_api.get_tasks_for_project(
            project_gid, opts={"opt_fields": OPT_FIELDS, "completed_since": desde_utc.isoformat(), "limit": 100}))
    except Exception as e:
        raise ErrorAsana(f"proyecto {project_gid}: {e}") from e

    casos = []
    for t in tareas:
        if _es_automatico(t):
            continue
        caso = caso_desde_tarea(t, zona, anonimizar_texto)
        if caso["creado"] and inicio <= caso["creado"] < fin:
            casos.append(caso)
    log.info("CSAC %s: %d casos en el período (%d tareas leídas)", project_gid, len(casos), len(tareas))
    return casos
