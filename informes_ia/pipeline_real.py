"""
El pipeline real: las piezas que generan un informe. Lo usan los dos modos:
el asíncrono (historial/servicio.py + worker.py) y el sincrónico
(service.generar_reporte). Es el único lugar que conecta:

    preprocess.generar_resumen()      → pre-procesa la base de TecnoMonitor (fase preparación)
    ai_report.generar_json_con_ia()   → llama a Gemini                       (fase reintentable)
    ai_report.completar_con_cifras()  → cifras y control de calidad desde el código
    db.generar_grafico_historico()    → PNG real
    render.renderizar_pdf_desde_json()→ PDF real

Puntos clave de diseño (ARQUITECTURA.md):
  - La preparación (leer DB, pre-procesar, Asana, manuales) corre UNA vez: va
    en `preparar_contexto`, NO se reintenta.
  - Sólo la llamada a Gemini es reintentable: va en `generador_ia`, que
    recibe el contexto ya preparado.
  - Si Gemini devuelve 429 con un retryDelay, se respeta (FalloRed.retry_delay_s).
"""
from __future__ import annotations

import tempfile
from datetime import timedelta
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from google import genai

from . import ai_report, ai_report_uso, asana_client, casos_csac, db, docs_context, grupo, preprocess, render, uso_soporte
from .conexion import a_datetime
from .event_tracker import cobertura
from .fuentes import FuenteDatos, resolver
from .config import Settings, get_settings
from .config_dinamica import get_configuracion
from .historial.servicio import FalloRed
from .historial.validacion import RespuestaInvalida
from .logging_utils import get_logger

log = get_logger(__name__)


class HospitalInexistente(RespuestaInvalida):
    """El hospital no está en hospitales_metadata. No se reintenta."""


class SinDatos(RespuestaInvalida):
    """Ninguna de las fuentes tiene datos para el período. No se reintenta."""


@dataclass
class ContextoReporte:
    """Todo lo que la llamada a la IA necesita, ya pre-procesado UNA vez."""
    resumen: dict[str, Any]
    asana_txt: dict[str, list[str]]
    hospital_nombre: str
    pdfs: list[Any]
    tipo_reporte: str
    # Informe de grupo: {"id", "nombre", "hospital_ids"}. None = informe de un hospital.
    grupo: dict[str, Any] | None = None
    hospital_id: str | None = None
    # Formato "uso_soporte": la petición completa (sitios, cliente, contexto del usuario).
    peticion: dict[str, Any] | None = None


# Tope de casos de un sitio: más es casi seguro un proyecto compartido mal configurado.
MAX_CASOS_SITIO = 600


def es_uso_soporte(peticion: dict[str, Any]) -> bool:
    return peticion.get("formato") == "uso_soporte"


class PipelineReal:
    """
    Provee las piezas que ServicioReportes inyecta:
      - preparar_contexto(peticion) -> ContextoReporte   (una vez)
      - generador_ia(contexto)      -> dict              (reintentable)
      - generar_grafico_png(peticion) -> bytes | None
      - render_pdf(data, png)       -> bytes
    """

    def __init__(
        self,
        settings: Settings | None = None,
        client: genai.Client | None = None,
        fuente: FuenteDatos | None = None,
    ):
        """
        fuente: de dónde leer los datos (fuentes.py). En producción el server pasa su
        FuenteServer (lee Postgres); sin fuente se usa DATABASE_URL / DB_FILENAME del
        .env con el esquema viejo (FuenteSQL), para el laboratorio.
        """
        self.settings = settings or get_settings()
        self.client = client or genai.Client(api_key=self.settings.gemini_api_key)
        self._fuente = fuente

    @property
    def fuente(self) -> FuenteDatos:
        # Se resuelve al primer uso: crear el pipeline no necesita la base disponible.
        if self._fuente is None:
            self._fuente = resolver(self.settings.database_url)
        return self._fuente

    # ── FASE 1: preparación (una vez, NO se reintenta) ───────────────────

    def preparar_contexto(self, peticion: dict[str, Any]) -> ContextoReporte:
        if es_uso_soporte(peticion):
            return self._preparar_contexto_uso(peticion)
        if peticion.get("alcance") == "grupo":
            return self._preparar_contexto_grupo(peticion)
        hospital_id = peticion["hospital_id"]
        fecha_inicio = peticion["fecha_inicio"]
        fecha_fin = peticion["fecha_fin"]
        tipo_reporte = peticion.get("tipo_reporte", "cliente")
        fuente = self.fuente

        config_hospital = db.obtener_config_hospital(fuente, hospital_id)
        if not config_hospital:
            raise HospitalInexistente(f"hospital '{hospital_id}' no está en hospitales_metadata")

        config_dinamica = get_configuracion(fuente)
        try:
            resumen = preprocess.generar_resumen(
                fuente, hospital_id, fecha_inicio, fecha_fin, config=config_dinamica
            )
        except preprocess.SinDatosParaElPeriodo as e:
            raise SinDatos(f"sin datos: {e}") from e

        asana_txt = asana_client.obtener_tareas_asana(
            self.settings.asana_access_token, config_hospital["asana_id"],
            fecha_inicio, fecha_fin,
            zona_horaria=self.settings.zona_horaria,
            anonimizar=self.settings.anonimizar_asana,
        )
        if not self.settings.asana_access_token:
            resumen.setdefault("control_calidad", []).append(
                "Asana sin configurar: no se incluyeron casos de gestión ni tickets."
            )
        pdfs = docs_context.cargar_contexto_persistente(
            self.client, self.settings.carpeta_docs, self.settings.cache_file
        )

        log.info("Contexto preparado para %s (se hace una sola vez)", hospital_id)
        return ContextoReporte(
            resumen=resumen, asana_txt=asana_txt,
            hospital_nombre=config_hospital["nombre"], pdfs=pdfs,
            tipo_reporte=tipo_reporte, hospital_id=hospital_id,
        )

    def _preparar_contexto_grupo(self, peticion: dict[str, Any]) -> ContextoReporte:
        """
        Grupo: la petición trae los hospitales ya resueltos por el server
        (peticion["grupo"] = {"id", "nombre", "hospital_ids"}). Sin Asana ni manuales:
        los incidentes salen de la tabla de alertas (ver grupo.py).
        """
        datos_grupo = peticion.get("grupo") or {}
        if not datos_grupo.get("hospital_ids"):
            raise HospitalInexistente(f"el grupo '{datos_grupo.get('nombre')}' no tiene hospitales")
        fuente = self.fuente
        resumen = grupo.generar_resumen_grupo(
            fuente, datos_grupo, peticion["fecha_inicio"], peticion["fecha_fin"],
            config=get_configuracion(fuente),
        )
        if not resumen["agregados"]["hospitales_con_datos"]:
            raise SinDatos(f"ningún hospital del grupo '{datos_grupo.get('nombre')}' tiene reportes en el período")
        return ContextoReporte(
            resumen=resumen, asana_txt={"humanos": [], "automaticos": []},
            hospital_nombre=datos_grupo.get("nombre") or "grupo", pdfs=[],
            tipo_reporte=peticion.get("tipo_reporte", "cliente"), grupo=datos_grupo,
        )

    def _preparar_contexto_uso(self, peticion: dict[str, Any]) -> ContextoReporte:
        """
        Informe de servicio de soporte y uso clínico. La petición la arma el server:
        {"formato": "uso_soporte", "sitios": [{"hospital_id", "nombre", "csac_project_id"}],
         "cliente", "contexto": {...}, "elaborado_por": {...}, fecha_inicio, fecha_fin (inclusive)}.
        Si Asana falla en un sitio, el informe NO sale con 0 casos: se corta con error.
        """
        sitios = peticion.get("sitios") or []
        if not sitios:
            raise HospitalInexistente("el informe de uso y soporte no tiene sitios")
        inicio = a_datetime(peticion["fecha_inicio"]).replace(tzinfo=None)
        # fecha_fin llega inclusive ("... 23:59:59"): el cálculo usa fin exclusivo.
        fin = a_datetime(peticion["fecha_fin"]).replace(tzinfo=None)
        fin = fin.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)

        # Un proyecto compartido (CSAC_REPORTES, CSAC_MONITOR) trae los casos de todos los
        # hospitales: el mismo gid en dos sitios o demasiados casos en uno es un error de
        # configuración, no datos (01/12: Chubut con CSAC_REPORTES en los tres sitios, 1922 c/u).
        gids = [(s.get("csac_project_id") or "").strip() for s in sitios]
        repetidos = sorted({g for g in gids if g and gids.count(g) > 1})
        if repetidos:
            raise SinDatos(f"el proyecto de Asana {', '.join(repetidos)} está cargado en más de un sitio: "
                           "cada sitio necesita su propio proyecto (el del hospital o su '/ CSAC')")
        casos_por_sitio: dict[str, list[dict[str, Any]] | None] = {}
        for s in sitios:
            gid = (s.get("csac_project_id") or "").strip()
            if not gid:
                casos_por_sitio[s["hospital_id"]] = None
                continue
            try:
                crudos = casos_csac.casos_csac(
                    self.settings.asana_access_token, gid, inicio, fin,
                    zona_horaria=self.settings.zona_horaria, anonimizar_texto=self.settings.anonimizar_asana)
            except casos_csac.ErrorAsana as e:
                raise FalloRed(f"Asana ({s.get('nombre') or s['hospital_id']}): {e}") from e
            if len(crudos) > MAX_CASOS_SITIO:
                raise SinDatos(f"{s.get('nombre') or s['hospital_id']}: el proyecto de Asana {gid} tiene "
                               f"{len(crudos)} casos en el período; parece un proyecto compartido (ej. "
                               "CSAC_REPORTES). Cargar el proyecto del hospital o su '/ CSAC'")
            casos_por_sitio[s["hospital_id"]] = [uso_soporte.normalizar_caso(c, s["hospital_id"]) for c in crudos]

        resumen = uso_soporte.generar_resumen(self.fuente, sitios, inicio, fin, casos_por_sitio)
        if not resumen["totales"]["admitidos"] and not resumen["totales"]["firmados"] and not resumen["casos"]:
            raise SinDatos("ningún sitio tiene KPIs de RIS/PACS ni casos de soporte en el período")
        return ContextoReporte(
            resumen=resumen, asana_txt={"humanos": [], "automaticos": []},
            hospital_nombre=peticion.get("cliente") or sitios[0].get("nombre") or sitios[0]["hospital_id"],
            pdfs=[], tipo_reporte=peticion.get("tipo_reporte", "cliente"),
            grupo=peticion.get("grupo"), hospital_id=peticion.get("hospital_id"), peticion=peticion,
        )

    # ── FASE 2: llamada a la IA (reintentable) ───────────────────────────

    def generador_ia(self, contexto: ContextoReporte) -> dict[str, Any]:
        """
        Sólo la llamada a Gemini. NO re-preprocesa: usa el contexto ya listo.
        Error de API (incluido el 429 con su retryDelay) -> FalloRed;
        texto que no es JSON -> RespuestaInvalida.
        """
        if contexto.peticion is not None and es_uso_soporte(contexto.peticion):
            try:
                data = ai_report_uso.generar_json(
                    self.client, contexto.resumen, contexto.peticion.get("contexto") or {},
                    contexto.hospital_nombre, contexto.tipo_reporte, model_name=self.settings.gemini_model_json)
            except ai_report.ErrorAPIGemini as e:
                raise FalloRed(str(e), retry_delay_s=e.retry_delay_s) from e
            except ai_report.RespuestaNoJSON as e:
                raise RespuestaInvalida(str(e)) from e
            return ai_report_uso.completar_con_cifras(data, contexto.resumen, contexto.peticion)

        try:
            if contexto.grupo is not None:
                data = ai_report.generar_json_grupo(
                    self.client, contexto.resumen, contexto.tipo_reporte,
                    model_name=self.settings.gemini_model_json,
                )
            else:
                data = ai_report.generar_json_con_ia(
                    self.client, contexto.resumen, contexto.asana_txt, contexto.hospital_nombre,
                    contexto.pdfs, contexto.tipo_reporte,
                    model_name=self.settings.gemini_model_json, hospital_id=contexto.hospital_id,
                )
        except ai_report.ErrorAPIGemini as e:
            raise FalloRed(str(e), retry_delay_s=e.retry_delay_s) from e
        except ai_report.RespuestaNoJSON as e:
            raise RespuestaInvalida(str(e)) from e

        if contexto.grupo is not None:
            return ai_report.completar_con_cifras_grupo(data, contexto.resumen)
        return ai_report.completar_con_cifras(data, contexto.resumen, contexto.asana_txt)

    # ── gráfico y render ─────────────────────────────────────────────────

    def generar_grafico_png(self, peticion: dict[str, Any]) -> bytes | None:
        """Genera el PNG real y devuelve sus bytes (para guardar como BLOB)."""
        if es_uso_soporte(peticion):
            return None     # sus gráficos son SVG dentro del HTML (graficos_svg.py)
        if peticion.get("alcance") == "grupo":
            return self._grafico_grupo(peticion)
        hospital_id = peticion["hospital_id"]
        with tempfile.TemporaryDirectory() as td:
            ruta = Path(td) / "grafico.png"
            resultado = db.generar_grafico_historico(
                self.fuente, hospital_id,
                peticion["fecha_inicio"], peticion["fecha_fin"], ruta,
            )
            if resultado is None or not ruta.exists():
                return None
            return ruta.read_bytes()

    def _grafico_grupo(self, peticion: dict[str, Any]) -> bytes | None:
        """Disponibilidad por hospital (sólo horas de reporte: liviano)."""
        datos_grupo = peticion.get("grupo") or {}
        fuente = self.fuente
        umbral = get_configuracion(fuente).offline_minutes
        filas = []
        for hid in datos_grupo.get("hospital_ids") or []:
            horas = db.obtener_horas_reporte(fuente, hid, peticion["fecha_inicio"], peticion["fecha_fin"])
            pct, _ = cobertura(horas, a_datetime(peticion["fecha_inicio"]), a_datetime(peticion["fecha_fin"]), umbral)
            filas.append({"hospital_id": hid, "uptime_pct": pct})
        with tempfile.TemporaryDirectory() as td:
            ruta = Path(td) / "grafico.png"
            if db.generar_grafico_grupo(filas, f"Disponibilidad: {datos_grupo.get('nombre', '')}", ruta) is None:
                return None
            return ruta.read_bytes()

    def render_pdf(self, data: dict[str, Any], grafico_png: bytes | None) -> bytes:
        """Reconstruye el PDF desde el JSON + el PNG guardado."""
        with tempfile.TemporaryDirectory() as td:
            ruta_grafico = None
            if grafico_png:
                ruta_grafico = Path(td) / "grafico.png"
                ruta_grafico.write_bytes(grafico_png)
            ruta_pdf = Path(td) / "reporte.pdf"
            render.renderizar_pdf_desde_json(data, ruta_grafico, ruta_pdf)
            return ruta_pdf.read_bytes()
