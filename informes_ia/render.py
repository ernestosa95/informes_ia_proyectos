"""
Módulo 4: Renderizado del PDF final.

Toma el JSON generado por la IA (el "estado") + el gráfico PNG y los
combina con la plantilla Jinja2 para producir el PDF (la "vista").
Separar estado de vista permite re-renderizar el PDF sin volver a
llamar a la IA si sólo cambia el diseño.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from jinja2 import ChainableUndefined, Environment, FileSystemLoader, select_autoescape

from . import __version__
from .logging_utils import get_logger

log = get_logger(__name__)

_TEMPLATE_DIR = Path(__file__).parent / "templates"
_env = Environment(
    loader=FileSystemLoader(_TEMPLATE_DIR),
    autoescape=select_autoescape(["html", "j2"]),
    # Un campo que falta (ej. una sección borrada al editar el borrador) se muestra vacío en vez
    # de cortar la generación del PDF.
    undefined=ChainableUndefined,
)

COLORES_POR_TIPO = {
    "cliente": ("#3498db", "INFORME ESTRATÉGICO"),
    "interno": ("#c0392b", "REPORTE TÉCNICO INTERNO"),
}


def renderizar_html(data: dict[str, Any], grafico_uri: str | None = None) -> str:
    """HTML del informe (sin WeasyPrint): sirve para previsualizar y para tests."""
    meta = data.get("meta") or {}
    if meta.get("formato") == "uso_soporte":
        return renderizar_html_uso(data)
    tipo = meta.get("tipo", "interno")
    color_main, titulo_doc = COLORES_POR_TIPO.get(tipo, COLORES_POR_TIPO["interno"])
    pie = f"Generado por TecnoMonitor · informes_ia {__version__} · {tipo.upper()}"
    if meta.get("modelo"):
        pie += f" · redacción asistida por IA ({meta['modelo']})"
    plantilla = "reporte_grupo.html.j2" if meta.get("alcance") == "grupo" else "reporte.html.j2"
    template = _env.get_template(plantilla)
    return template.render(
        data=data, grafico=grafico_uri, color=color_main, titulo=titulo_doc, pie=pie.replace('"', "'"),
    )


def renderizar_pdf_desde_json(
    data: dict[str, Any], ruta_grafico: Path | None, ruta_salida_pdf: Path
) -> Path:
    log.info("Renderizando PDF -> %s", ruta_salida_pdf)

    from weasyprint import HTML  # acá y no arriba: necesita librerías del sistema

    grafico_uri = None
    if ruta_grafico is not None and Path(ruta_grafico).exists():
        grafico_uri = "file://" + str(Path(ruta_grafico).resolve())

    html_content = renderizar_html(data, grafico_uri)

    ruta_salida_pdf.parent.mkdir(parents=True, exist_ok=True)
    HTML(string=html_content).write_pdf(ruta_salida_pdf)
    log.info("PDF generado: %s", ruta_salida_pdf)
    return ruta_salida_pdf


def cargar_json(ruta_json: Path) -> dict[str, Any]:
    with open(ruta_json, "r", encoding="utf-8") as f:
        return json.load(f)


def guardar_json(data: dict[str, Any], ruta_json: Path) -> Path:
    ruta_json.parent.mkdir(parents=True, exist_ok=True)
    with open(ruta_json, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    return ruta_json


# ── informe de servicio de soporte y uso clínico (formato "uso_soporte") ────

_NUMEROS = {2: "dos", 3: "tres", 4: "cuatro", 5: "cinco", 6: "seis", 7: "siete", 8: "ocho", 9: "nueve", 10: "diez"}
_BANDA_SVG = ("<svg xmlns='http://www.w3.org/2000/svg' width='2100' height='150' viewBox='0 0 210 15' "
              "preserveAspectRatio='none'><rect width='210' height='12' fill='#0a6fb5'/>"
              "<path d='M0,12 C40,14.6 110,10.6 210,13.2 L210,12 Z' fill='#2aa7e0'/></svg>")
_BANDA = "data:image/svg+xml;base64," + __import__("base64").b64encode(_BANDA_SVG.encode()).decode()


def _coma(v: Any) -> str:
    if v is None:
        return "—"
    return f"{v:.1f}".replace(".", ",") if isinstance(v, float) else str(v)


def _horas(v: Any) -> str:
    if v is None:
        return "—"
    return f"{_coma(float(v)) if float(v) != int(v) else int(v)} h"


def _lineas(texto: Any) -> list[str]:
    if isinstance(texto, list):
        return [str(x).strip() for x in texto if str(x).strip()]
    return [l.strip().lstrip("-•· ").strip() for l in str(texto or "").splitlines() if l.strip()]


def _rango(meses: list[dict[str, Any]]) -> str:
    return f"{meses[0]['etiqueta']} – {meses[-1]['etiqueta']}" if meses else ""


def _imagen_portada() -> str | None:
    """En base64: así la misma página sirve para el PDF y para la vista previa en el navegador."""
    ruta = _TEMPLATE_DIR / "img" / "portada_uso_clinico.jpg"
    if not ruta.exists():
        return None
    return "data:image/jpeg;base64," + __import__("base64").b64encode(ruta.read_bytes()).decode()


def contexto_plantilla_uso(data: dict[str, Any]) -> dict[str, Any]:
    from . import graficos_svg as g
    from .uso_soporte import MESES_LARGOS

    c = data.get("cifras") or {}
    t = c.get("totales") or {}
    sitios = c.get("sitios") or []
    meses = c.get("meses") or []
    meses_ant = c.get("meses_anterior") or []
    serie = c.get("serie_mensual") or []
    tramos = c.get("tramos") or []
    notas = c.get("notas_datos") or []
    marcas = {(n["sitio"], n["periodo"]): n["marca"] for n in notas}

    def marca(hid: str, periodo: str | None = None) -> str:
        if periodo:
            return marcas.get((hid, periodo), "")
        return marcas.get((hid, "actual"), "") or marcas.get((hid, "anterior"), "")

    corte = len(meses) // 2 if len(tramos) >= 2 else None
    etiquetas = [m["etiqueta"] for m in serie]
    con_casos = t.get("tiempos") is not None
    grafico_uso = (g.barras_y_linea(etiquetas, [m["firmados"] for m in serie], [m["casos"] for m in serie],
                                    "Informes firmados por mes", "Casos de soporte por mes", corte)
                   if con_casos else
                   g.barras_y_linea(etiquetas, [m["firmados"] for m in serie], [m["admitidos"] for m in serie],
                                    "Informes firmados por mes", "Pacientes admitidos por mes", corte))
    promedios = None
    promedios_texto = ""
    if len(tramos) >= 2:
        a, b = tramos[0], tramos[1]
        promedios = (a["casos_promedio_mensual"], b["casos_promedio_mensual"])
        promedios_texto = (f"{_coma(a['casos_promedio_mensual'])} ({a['desde'][:3]}–{a['hasta'][:3]}) · "
                           f"{_coma(b['casos_promedio_mensual'])} ({b['desde'][:3]}–{b['hasta'][:3]})")
    n_meses = len(meses)
    anual = n_meses == 12
    fin = str((c.get("periodo") or {}).get("hasta") or "")[:4]
    rango_anterior_largo = ""
    if meses_ant:
        a0, a1 = meses_ant[0]["clave"], meses_ant[-1]["clave"]
        rango_anterior_largo = (f"de {MESES_LARGOS[int(a0[5:7]) - 1]} {a0[:4]} a "
                                f"{MESES_LARGOS[int(a1[5:7]) - 1]} {a1[:4]}")
    n = len(sitios)
    return {
        "banda": _BANDA,
        "portada_img": _imagen_portada(),
        "titulo_sitios": (f"en los {_NUMEROS.get(n, n)} sitios" if n > 1 else f"de {sitios[0]['nombre']}" if sitios else ""),
        "miles": g.miles, "coma": _coma, "horas": _horas, "lineas": _lineas, "marca": marca,
        "pct": lambda a, b: f"{100 * a / b:.1f} %".replace(".", ",") if b else "—",
        "notas_actual": [x for x in notas if x["periodo"] == "actual"],
        "notas_anterior": [x for x in notas if x["periodo"] == "anterior"],
        "largo_periodo": "últimos 12 meses" if anual else f"período de {n_meses} meses",
        "largo_anterior": "los 12 meses anteriores" if anual else "el período anterior",
        "rango_actual": _rango(meses), "rango_anterior": _rango(meses_ant),
        "rango_anterior_largo": rango_anterior_largo,
        "grafico_uso": grafico_uso,
        "grafico_dona": g.dona([s["admitidos"] for s in sitios], g.miles(t.get("admitidos"))),
        "grafico_casos": g.barras_con_promedios(etiquetas, [m["casos"] for m in serie], corte, promedios),
        "promedios_texto": promedios_texto,
        "colores": g.PALETA_SITIOS,
        "sitios_por_casos": sorted([s for s in sitios if s.get("tiempos")], key=lambda s: -s["tiempos"]["casos"]),
        "anio_siguiente": int(fin) + 1 if fin.isdigit() else "el próximo período",
    }


def renderizar_html_uso(data: dict[str, Any]) -> str:
    return _env.get_template("reporte_uso_soporte.html.j2").render(data=data, **contexto_plantilla_uso(data))
