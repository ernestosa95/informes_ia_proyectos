"""
Informe de SERVICIO DE SOPORTE Y USO CLÍNICO (formato "uso_soporte").

Es un informe de cuenta, por cliente (un grupo de sitios, ej. los cinco de PAMI) y por un
período largo (típicamente 12 meses): cuánto usó el cliente el RIS/PACS, cuánto soporte
pidió y qué se hizo además de la mesa de ayuda. Modelo: el informe de PAMI de nov-2026.

Todas las cifras las calcula este módulo; la IA sólo redacta (ai_report_uso.py):
  - uso clínico por sitio y por mes, desde los KPIs de RIS/PACS (mismas reglas que el
    "Reporte de Uso Clínico" del dashboard: generator_report.py del server);
  - comparación con el período anterior de igual duración;
  - cobertura de los datos por sitio y mes (meses sin datos o incompletos van como nota);
  - casos de soporte (proyecto "<sitio> / CSAC" de Asana): por mes, por sitio, tiempos.

Criterios:
  - Admitidos = suma de `admitidos` del RIS; informes firmados = `definitivos`;
    almacenados = `almacenados` del PACS. Se excluyen los AET de sistema (CLIENT, WADO,
    PACS) y la modalidad DOC, como en el dashboard.
  - Un mismo bloque (inicio, fin) que llegó dos veces (backfill + agente) se cuenta una vez.
  - Mes: calendario. Si el primer o el último mes del período tienen menos de
    DIAS_MINIMOS_MES días, se suman al mes vecino (el informe de PAMI va del 27/11 al 26/11
    y arranca en "dic 25").
"""
from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Iterable

from .conexion import a_datetime, a_dict
from .logging_utils import get_logger

log = get_logger(__name__)

EXCLUDED_AETS = {"CLIENT", "WADO", "PACS"}
EXCLUDED_MODS = {"DOC"}
DIAS_MINIMOS_MES = 7
# Cobertura mínima de un mes para no marcarlo como incompleto.
COBERTURA_MINIMA = 0.9
HORAS_RESOLUCION_RAPIDA = 24

MESES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]
MESES_LARGOS = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
                "septiembre", "octubre", "noviembre", "diciembre"]


# ── meses del período ───────────────────────────────────────────────────────

@dataclass(frozen=True)
class Mes:
    clave: str            # "2026-03"
    etiqueta: str         # "mar 26"
    desde: datetime       # inclusive
    hasta: datetime       # exclusivo


def _primero_de_mes(d: datetime) -> datetime:
    return d.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _mes_siguiente(d: datetime) -> datetime:
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def meses_del_periodo(inicio: datetime, fin: datetime) -> list[Mes]:
    """Meses calendario entre inicio y fin (fin exclusivo), con los extremos cortos absorbidos."""
    tramos: list[list[Any]] = []
    cursor = inicio
    while cursor < fin:
        corte = min(_mes_siguiente(cursor), fin)
        ref = _primero_de_mes(cursor)
        tramos.append([ref, cursor, corte])
        cursor = corte
    if len(tramos) > 1 and (tramos[0][2] - tramos[0][1]).days < DIAS_MINIMOS_MES:
        primero = tramos.pop(0)
        tramos[0][1] = primero[1]
    if len(tramos) > 1 and (tramos[-1][2] - tramos[-1][1]).days < DIAS_MINIMOS_MES:
        ultimo = tramos.pop()
        tramos[-1][2] = ultimo[2]
    return [Mes(f"{ref:%Y-%m}", f"{MESES[ref.month - 1]} {ref:%y}", desde, hasta)
            for ref, desde, hasta in tramos]


def _mes_de(meses: list[Mes], ts: datetime) -> Mes | None:
    for m in meses:
        if m.desde <= ts < m.hasta:
            return m
    return None


def nombre_mes(m: Mes) -> str:
    """'febrero' (o 'febrero de 2026' si el período cruza años lo decide quien llama)."""
    return MESES_LARGOS[int(m.clave[5:7]) - 1]


# ── uso clínico ─────────────────────────────────────────────────────────────

def _bloques_unicos(filas: Iterable[tuple[Any, Any]]) -> list[tuple[datetime, float | None, dict]]:
    """
    (application_metrics, hora) -> [(inicio del bloque, horas que cubre, metrics)], sin
    repetir el mismo bloque. Gana el último que llegó (las filas vienen en orden de inserción).
    """
    unicos: dict[tuple, tuple[datetime, float | None, dict]] = {}
    for metrics, hora in filas:
        m = a_dict(metrics) or {}
        inicio = a_datetime(m.get("start_time_extraction")) or a_datetime(hora)
        if inicio is None:
            continue
        inicio = inicio.replace(tzinfo=None)
        fin = a_datetime(m.get("end_time_extraction"))
        horas = m.get("extraction_interval_hours")
        if fin is not None:
            horas = (fin.replace(tzinfo=None) - inicio).total_seconds() / 3600
        try:
            horas = float(horas) if horas is not None else None
        except (TypeError, ValueError):
            horas = None
        unicos[(inicio, m.get("end_time_extraction"))] = (inicio, horas, m)
    return sorted(unicos.values(), key=lambda b: b[0])


def _sumar_bloque(m: dict) -> dict[str, int]:
    tot = {"admitidos": 0, "asociados": 0, "firmados": 0, "almacenados": 0}
    for item in m.get("ris") or []:
        aet = (item.get("aet") or "").upper().strip()
        equipo = (item.get("equipo") or "").upper().strip()
        if aet in EXCLUDED_AETS or equipo in EXCLUDED_AETS or (item.get("mod") or "") in EXCLUDED_MODS:
            continue
        tot["admitidos"] += int(item.get("admitidos") or 0)
        tot["asociados"] += int(item.get("con_imagen") or 0)
        tot["firmados"] += int(item.get("definitivos") or 0)
    for item in m.get("pacs") or []:
        aet = (item.get("aet") or "").upper().strip()
        if aet in EXCLUDED_AETS or (item.get("mod") or "") in EXCLUDED_MODS:
            continue
        tot["almacenados"] += int(item.get("almacenados") or 0)
    return tot


def uso_mensual(filas: Iterable[tuple[Any, Any]], meses: list[Mes]) -> dict[str, dict[str, Any]]:
    """
    Por mes: admitidos, asociados, firmados, almacenados, horas cubiertas y cobertura
    (horas cubiertas / horas del mes). {clave_mes: {...}}
    """
    salida = {m.clave: {"admitidos": 0, "asociados": 0, "firmados": 0, "almacenados": 0,
                        "horas_cubiertas": 0.0, "bloques": 0} for m in meses}
    for inicio, horas, metrics in _bloques_unicos(filas):
        mes = _mes_de(meses, inicio)
        if mes is None:
            continue
        acum = salida[mes.clave]
        for k, v in _sumar_bloque(metrics).items():
            acum[k] += v
        acum["bloques"] += 1
        acum["horas_cubiertas"] += horas if horas and horas > 0 else 0.0
    for m in meses:
        acum = salida[m.clave]
        horas_mes = (m.hasta - m.desde).total_seconds() / 3600
        if acum["bloques"] == 0:
            acum["cobertura"] = 0.0
        elif acum["horas_cubiertas"] > 0:
            acum["cobertura"] = round(min(acum["horas_cubiertas"] / horas_mes, 1.0), 3)
        else:
            acum["cobertura"] = None    # bloques sin duración: no se puede medir
        acum["horas_cubiertas"] = round(acum["horas_cubiertas"], 1)
    return salida


def _faltantes(mensual: dict[str, dict[str, Any]], meses: list[Mes]) -> dict[str, list[str]]:
    """Meses sin datos y meses incompletos (cobertura < COBERTURA_MINIMA)."""
    sin, incompletos = [], []
    for m in meses:
        c = mensual[m.clave].get("cobertura")
        if c == 0.0:
            sin.append(m.clave)
        elif c is not None and c < COBERTURA_MINIMA:
            incompletos.append(m.clave)
    return {"sin_datos": sin, "incompletos": incompletos}


# ── casos de soporte ────────────────────────────────────────────────────────

def _horas(desde: datetime | None, hasta: datetime | None) -> float | None:
    if desde is None or hasta is None:
        return None
    return max((hasta - desde).total_seconds() / 3600, 0.0)


def _mediana(valores: list[float]) -> float | None:
    return round(statistics.median(valores), 1) if valores else None


def _redondear_horas(h: float | None) -> float | None:
    """Mediana para mostrar: enteros desde 10 h, medias horas por debajo (8,5 h)."""
    if h is None:
        return None
    return float(round(h)) if h >= 10 else round(h * 2) / 2


def resumen_casos(casos: list[dict[str, Any]]) -> dict[str, Any]:
    """Totales de una lista de casos (ya filtrados al período)."""
    resueltos = [c for c in casos if c.get("completado")]
    horas = [h for h in (c.get("horas_resolucion") for c in resueltos) if h is not None]
    rapidos = sum(1 for h in horas if h < HORAS_RESOLUCION_RAPIDA)
    return {
        "casos": len(casos),
        "resueltos": len(resueltos),
        "resueltos_pct": round(100 * len(resueltos) / len(casos)) if casos else None,
        "abiertos": len(casos) - len(resueltos),
        "mediana_horas": _redondear_horas(_mediana(horas)),
        "menos_24h_pct": round(100 * rapidos / len(horas)) if horas else None,
    }


def normalizar_caso(t: dict[str, Any], sitio: str) -> dict[str, Any]:
    """Caso de asana_casos.casos_csac -> caso con fechas locales y horas de resolución."""
    creado = a_datetime(t.get("creado"))
    cerrado = a_datetime(t.get("cerrado"))
    creado = creado.replace(tzinfo=None) if creado else None
    cerrado = cerrado.replace(tzinfo=None) if cerrado else None
    completado = bool(t.get("completado"))
    return {
        "gid": t.get("gid"), "sitio": sitio, "titulo": t.get("titulo") or "",
        "descripcion": t.get("descripcion") or "", "categorias": t.get("categorias") or {},
        "creado": creado, "cerrado": cerrado, "completado": completado,
        "horas_resolucion": _horas(creado, cerrado) if completado else None,
    }


# ── resumen completo ────────────────────────────────────────────────────────

def _variacion(antes: int, ahora: int) -> dict[str, Any]:
    if not antes:
        return {"pct": None, "texto": "nuevo" if ahora else "—"}
    pct = round(100 * (ahora - antes) / antes)
    return {"pct": pct, "texto": f"{pct:+d} %"}


def _por_mil(casos: int | None, admitidos: int) -> float | None:
    if casos is None or not admitidos:
        return None
    return round(1000 * casos / admitidos, 1)


def periodo_anterior(inicio: datetime, fin: datetime) -> tuple[datetime, datetime]:
    """Mismo largo, inmediatamente antes. Para 12 meses, el año anterior."""
    return inicio - (fin - inicio), inicio


def generar_resumen(
    fuente,
    sitios: list[dict[str, Any]],
    inicio: datetime,
    fin: datetime,
    casos_por_sitio: dict[str, list[dict[str, Any]] | None],
) -> dict[str, Any]:
    """
    sitios: [{"hospital_id", "nombre"}] en el orden en que van en las tablas.
    casos_por_sitio: {hospital_id: [casos normalizados] | None (sin proyecto CSAC)}.
    fin es exclusivo.
    """
    meses = meses_del_periodo(inicio, fin)
    ant_ini, ant_fin = periodo_anterior(inicio, fin)
    meses_ant = meses_del_periodo(ant_ini, ant_fin)
    fmt = "%Y-%m-%d %H:%M:%S"

    filas_sitio, control = [], []
    serie = {m.clave: {"firmados": 0, "admitidos": 0, "almacenados": 0, "casos": 0} for m in meses}
    todos_los_casos: list[dict[str, Any]] = []

    for s in sitios:
        hid, nombre = s["hospital_id"], s.get("nombre") or s["hospital_id"]
        uso = uso_mensual(fuente.obtener_uso_crudo(hid, inicio.strftime(fmt), fin.strftime(fmt)), meses)
        uso_ant = uso_mensual(fuente.obtener_uso_crudo(hid, ant_ini.strftime(fmt), ant_fin.strftime(fmt)), meses_ant)
        tot = {k: sum(uso[m.clave][k] for m in meses) for k in ("admitidos", "asociados", "firmados", "almacenados")}
        tot_ant = {k: sum(uso_ant[m.clave][k] for m in meses_ant) for k in ("admitidos", "firmados", "almacenados")}
        for m in meses:
            for k in ("firmados", "admitidos", "almacenados"):
                serie[m.clave][k] += uso[m.clave][k]

        casos = casos_por_sitio.get(hid)
        if casos is None:
            control.append(f"{nombre}: sin proyecto CSAC configurado; no se cuentan sus casos de soporte.")
        else:
            casos = [c for c in casos if c.get("creado") and inicio <= c["creado"] < fin]
            todos_los_casos.extend(casos)
            for c in casos:
                mes = _mes_de(meses, c["creado"])
                if mes:
                    serie[mes.clave]["casos"] += 1

        rc = resumen_casos(casos) if casos is not None else None
        filas_sitio.append({
            "hospital_id": hid, "nombre": nombre,
            **tot,
            "anterior": tot_ant,
            "variacion_admitidos": _variacion(tot_ant["admitidos"], tot["admitidos"]),
            "variacion_firmados": _variacion(tot_ant["firmados"], tot["firmados"]),
            "casos": rc["casos"] if rc else None,
            "casos_por_mil": _por_mil(rc["casos"] if rc else None, tot["admitidos"]),
            "tiempos": rc,
            "faltantes": _faltantes(uso, meses),
            "faltantes_anterior": _faltantes(uso_ant, meses_ant),
            "mensual": {m.clave: uso[m.clave] for m in meses},
        })
        if not any(uso[m.clave]["bloques"] for m in meses):
            control.append(f"{nombre}: sin KPIs de RIS/PACS en todo el período.")

    total = {k: sum(f[k] for f in filas_sitio) for k in ("admitidos", "asociados", "firmados", "almacenados")}
    total_ant = {k: sum(f["anterior"][k] for f in filas_sitio) for k in ("admitidos", "firmados", "almacenados")}
    con_casos = [f for f in filas_sitio if f["casos"] is not None]
    rc_total = resumen_casos(todos_los_casos) if con_casos else None
    adm_con_casos = sum(f["admitidos"] for f in con_casos)

    resumen = {
        "formato": "uso_soporte",
        "periodo": {"desde": inicio, "hasta": fin - timedelta(seconds=1),
                    "anterior_desde": ant_ini, "anterior_hasta": ant_fin - timedelta(seconds=1)},
        "meses": [{"clave": m.clave, "etiqueta": m.etiqueta, "desde": m.desde, "hasta": m.hasta} for m in meses],
        "meses_anterior": [{"clave": m.clave, "etiqueta": m.etiqueta} for m in meses_ant],
        "sitios": filas_sitio,
        "totales": {
            **total,
            "anterior": total_ant,
            "variacion_admitidos": _variacion(total_ant["admitidos"], total["admitidos"]),
            "variacion_firmados": _variacion(total_ant["firmados"], total["firmados"]),
            "casos": rc_total["casos"] if rc_total else None,
            "casos_por_mil": _por_mil(rc_total["casos"] if rc_total else None, adm_con_casos),
            "tiempos": rc_total,
        },
        "serie_mensual": [{"clave": m.clave, "etiqueta": m.etiqueta, **serie[m.clave]} for m in meses],
        "tramos": _tramos(meses, serie),
        "casos": sorted(todos_los_casos, key=lambda c: c["creado"]),
        "control_calidad": control,
    }
    resumen["notas_datos"] = notas_de_datos(resumen)
    return resumen


def _tramos(meses: list[Mes], serie: dict[str, dict[str, int]]) -> list[dict[str, Any]] | None:
    """
    Primera y segunda mitad del período (para que la IA compare sin calcular): informes
    firmados, casos, promedio mensual de casos y casos cada 1.000 informes firmados.
    """
    if len(meses) < 4:
        return None
    mitad = len(meses) // 2
    salida = []
    for parte in (meses[:mitad], meses[mitad:]):
        firmados = sum(serie[m.clave]["firmados"] for m in parte)
        casos = sum(serie[m.clave]["casos"] for m in parte)
        salida.append({
            "desde": parte[0].etiqueta, "hasta": parte[-1].etiqueta, "meses": len(parte),
            "firmados": firmados, "casos": casos,
            "casos_promedio_mensual": round(casos / len(parte), 1),
            "casos_cada_mil_firmados": round(1000 * casos / firmados) if firmados else None,
        })
    a, b = salida
    salida.append({
        "firmados_multiplicado_por": round(b["firmados"] / a["firmados"], 1) if a["firmados"] else None,
        "casos_multiplicado_por": round(b["casos"] / a["casos"], 1) if a["casos"] else None,
    })
    return salida


def _lista_meses(claves: list[str], cruza_anios: bool) -> str:
    nombres = []
    for c in claves:
        n = MESES_LARGOS[int(c[5:7]) - 1]
        nombres.append(f"{n} de {c[:4]}" if cruza_anios else n)
    if len(nombres) == 1:
        return nombres[0]
    return ", ".join(nombres[:-1]) + " y " + nombres[-1]


def notas_de_datos(resumen: dict[str, Any]) -> list[dict[str, str]]:
    """
    Notas al pie sobre datos faltantes, por sitio: [{"sitio", "marca", "texto", "periodo"}].
    marca "*" = período actual, "†" = sólo el período de comparación.
    """
    notas = []
    for f in resumen["sitios"]:
        act, ant = f["faltantes"], f["faltantes_anterior"]
        partes = []
        if act["incompletos"]:
            partes.append(f"registros incompletos en {_lista_meses(act['incompletos'], True)}")
        if act["sin_datos"]:
            partes.append(f"sin datos de {_lista_meses(act['sin_datos'], True)}")
        if partes:
            notas.append({"sitio": f["hospital_id"], "nombre": f["nombre"], "marca": "*",
                          "periodo": "actual", "texto": f"{f['nombre']}: {' y '.join(partes)}."})
        partes_ant = []
        if ant["sin_datos"] and len(ant["sin_datos"]) < len(resumen["meses_anterior"]):
            partes_ant.append(f"no tiene datos de {_lista_meses(ant['sin_datos'], True)}")
        if ant["incompletos"]:
            partes_ant.append(f"tiene registros incompletos en {_lista_meses(ant['incompletos'], True)}")
        if len(ant["sin_datos"]) == len(resumen["meses_anterior"]) and f["anterior"]["admitidos"] == 0:
            partes_ant = ["no hay datos del período anterior"]
        if partes_ant and not partes:
            notas.append({"sitio": f["hospital_id"], "nombre": f["nombre"], "marca": "†",
                          "periodo": "anterior",
                          "texto": f"{f['nombre']}: el período anterior {' y '.join(partes_ant)}."})
        elif partes_ant:
            notas[-1]["texto"] += f" El período anterior {' y '.join(partes_ant)}."
    return notas
