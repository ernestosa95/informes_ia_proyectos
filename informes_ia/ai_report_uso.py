"""
Textos del informe de SERVICIO DE SOPORTE Y USO CLÍNICO (formato "uso_soporte").

Igual que ai_report.py: la IA sólo redacta y el código pone las cifras. Además:
  - TEMAS: la IA agrupa los casos y devuelve, por tema, los IDs de sus casos ("C12"). La
    cantidad de casos de cada tema la cuenta el código. Un ID inventado se descarta y un caso
    que la IA no ubicó va a "Otros", así el total de la tabla siempre coincide con los casos.
  - CONTEXTO DEL USUARIO: lo que no está en TecnoMonitor (obras, capacitaciones, proyectos,
    acuerdos con el cliente) lo carga una persona: por cliente (grupo), por sitio y en el
    pedido. Es la fuente de "Más allá de la mesa de ayuda" y de las propuestas, junto con los
    casos. La IA no puede agregar nada que no esté en los datos, los casos o ese contexto.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

from google import genai

from . import audiencia, contexto_dominio
from .ai_report import REGLAS_DE_DATOS, TipoReporteInvalido, _llamar_gemini
from .logging_utils import get_logger

log = get_logger(__name__)

_LISTA = {"type": "array", "items": {"type": "string"}}

ESQUEMA_USO_SOPORTE: dict[str, Any] = {
    "type": "object",
    "properties": {
        "meta": {
            "type": "object",
            "properties": {"tipo": {"type": "string"}, "fecha": {"type": "string"}, "hospital": {"type": "string"}},
            "required": ["tipo", "fecha", "hospital"],
        },
        "titular": {
            "type": "object",
            "properties": {"destacado": {"type": "string"}, "texto": {"type": "string"}},
            "required": ["destacado", "texto"],
        },
        "titulo_uso": {"type": "string"},
        "lectura_uso": {"type": "string"},
        "lectura_casos": {"type": "string"},
        "temas": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "tema": {"type": "string"},
                    "descripcion": {"type": "string"},
                    "casos": _LISTA,
                },
                "required": ["tema", "descripcion", "casos"],
            },
        },
        "preventivo": {
            "type": "object",
            "properties": {
                "monitoreo": {"type": "string"},
                "integracion_seguridad": _LISTA,
                "infraestructura": _LISTA,
                "funcionalidades": _LISTA,
                "capacitacion": _LISTA,
            },
            "required": ["monitoreo", "integracion_seguridad", "infraestructura", "funcionalidades", "capacitacion"],
        },
        "propuestas": _LISTA,
    },
    "required": ["meta", "titular", "titulo_uso", "lectura_uso", "lectura_casos", "temas", "preventivo", "propuestas"],
}

INSTRUCCIONES = """
QUÉ ESCRIBIR EN CADA CAMPO:
- titular.destacado: UNA oración, la conclusión principal del período, con la cifra que la
  sostiene si la hay (ej. "Con el mismo volumen de pacientes, los informes firmados se duplicaron.").
- titular.texto: dos o tres oraciones que la explican con cifras de los datos (admitidos,
  informes firmados, variación frente al período anterior, casos cada 1.000 admisiones).
- titulo_uso: título corto, en forma de afirmación, para la página de uso clínico y soporte
  (ej. "La demanda de soporte acompañó la adopción del informe digital").
- lectura_uso: lectura del gráfico de informes firmados y casos por mes. Usá el bloque
  "tramos" (primera y segunda mitad del período): no calcules otras cifras.
- lectura_casos: lectura del gráfico de casos por mes: cuándo hubo más demanda y por qué,
  sólo si el motivo surge de los casos o del contexto.
- temas: agrupá TODOS los casos en 5 a 9 temas (ej. "Imágenes y PACS", "Usuarios y accesos",
  "Integración con <sistema>", "Hardware de estaciones"). Por tema: nombre corto, en
  "casos" los IDs exactos de sus casos ("C1", "C2"...; cada caso en un solo tema) y en
  "descripcion" una o dos oraciones con qué incluye y cómo se resolvió, con nombres de sitios
  si ayuda. No pongas cantidades: las cuenta el sistema.
- preventivo: trabajo que no es la mesa de ayuda. Salen del CONTEXTO DEL CLIENTE y de los casos
  (pedidos de mejora, puestas en marcha, mantenimientos), NUNCA de suposiciones:
  - monitoreo: un párrafo breve sobre el monitoreo remoto permanente (servidores,
    almacenamiento, backups, integraciones) y, si el contexto o los casos lo mencionan, un
    hecho concreto en que el monitoreo detectó algo.
  - integracion_seguridad, infraestructura, funcionalidades (nuevas funcionalidades y equipos),
    capacitacion: viñetas cortas (una línea cada una). Lista vacía si no hay material.
- propuestas: de 2 a 5 propuestas para el próximo período, concretas, a partir de los temas
  más frecuentes, los pendientes del contexto y los casos abiertos. Formato "Título: detalle".
  Un pendiente con sub-ítems va en una sola propuesta, con los sub-ítems separados por " | ".
"""

VOCABULARIO = """
VOCABULARIO:
- Hablá de "casos de soporte", "mesa de ayuda", "sitios", "integraciones", "informe digital",
  "PACS", "RIS". Los sistemas del cliente (ej. SISGH) se nombran como figuran en los casos.
- NO uses identificadores internos: nombres de VMs o servidores (ARP19APPV...), el agente de
  monitoreo, Logstash, Elastic, MSSQLSERVER, iDRAC, CHECKDB, ni nombres de campos de los datos.
- No culpes al cliente ni a terceros; no prometas niveles de servicio.
"""

REGLAS_CONTEXTO = """
SOBRE EL CONTEXTO DEL CLIENTE:
- Lo escribió el equipo: son hechos ciertos que no están en el sistema (obras, capacitaciones,
  proyectos, acuerdos). Usalo para "preventivo", "propuestas" y para explicar los datos.
- Si dice algo sobre una cifra, valen las cifras de los datos.
- No agregues hechos, fechas, nombres ni equipos que no estén en los datos, los casos o el contexto.
"""


def vista_ia(resumen: dict[str, Any], contexto: dict[str, Any]) -> dict[str, Any]:
    """Lo que ve la IA: cifras ya calculadas, casos con ID corto y el contexto del usuario."""
    sitios = [{
        "sitio": f["nombre"],
        "pacientes_admitidos": f["admitidos"], "informes_firmados": f["firmados"],
        "estudios_almacenados": f["almacenados"],
        "periodo_anterior": {"pacientes_admitidos": f["anterior"]["admitidos"],
                             "informes_firmados": f["anterior"]["firmados"]},
        "variacion_admitidos": f["variacion_admitidos"]["texto"],
        "variacion_firmados": f["variacion_firmados"]["texto"],
        "casos_de_soporte": f["casos"], "casos_cada_mil_admisiones": f["casos_por_mil"],
        "tiempos": f["tiempos"],
        "datos_faltantes": f["faltantes"],
    } for f in resumen["sitios"]]
    t = resumen["totales"]
    return {
        "periodo": {"desde": str(resumen["periodo"]["desde"])[:10], "hasta": str(resumen["periodo"]["hasta"])[:10],
                    "anterior": f"{str(resumen['periodo']['anterior_desde'])[:10]} al "
                                f"{str(resumen['periodo']['anterior_hasta'])[:10]}"},
        "totales": {
            "pacientes_admitidos": t["admitidos"], "informes_firmados": t["firmados"],
            "estudios_almacenados": t["almacenados"],
            "periodo_anterior": {"pacientes_admitidos": t["anterior"]["admitidos"],
                                 "informes_firmados": t["anterior"]["firmados"]},
            "variacion_admitidos": t["variacion_admitidos"]["texto"],
            "variacion_firmados": t["variacion_firmados"]["texto"],
            "casos_de_soporte": t["casos"], "casos_cada_mil_admisiones": t["casos_por_mil"],
            "tiempos": t["tiempos"],
        },
        "sitios": sitios,
        "serie_mensual": [{k: m[k] for k in ("etiqueta", "firmados", "admitidos", "casos")}
                          for m in resumen["serie_mensual"]],
        "tramos": resumen["tramos"],
        "notas_sobre_datos": [n["texto"] for n in resumen["notas_datos"]],
        "casos": [{
            "id": f"C{i}", "sitio": _nombre_sitio(resumen, c["sitio"]),
            "fecha": c["creado"].strftime("%d/%m/%Y") if c.get("creado") else None,
            "estado": "resuelto" if c.get("completado") else "abierto",
            "titulo": c["titulo"], "descripcion": c["descripcion"],
            **({"clasificacion": c["categorias"]} if c.get("categorias") else {}),
        } for i, c in enumerate(resumen["casos"], 1)],
        "contexto_del_cliente": contexto,
    }


def _nombre_sitio(resumen: dict[str, Any], hospital_id: str) -> str:
    for f in resumen["sitios"]:
        if f["hospital_id"] == hospital_id:
            return f["nombre"]
    return hospital_id


def construir_prompt(resumen: dict[str, Any], contexto: dict[str, Any], cliente: str, tipo_reporte: str) -> str:
    if tipo_reporte not in (audiencia.CLIENTE, audiencia.INTERNO):
        raise TipoReporteInvalido(f"Tipo de reporte '{tipo_reporte}' no reconocido")
    publico = ("la dirección y las áreas de sistemas del cliente" if tipo_reporte == audiencia.CLIENTE
               else "el equipo propio (Tecnoimagen / TecnoMonitor)")
    return f"""
    ACTÚA COMO PROJECT MANAGER DE CUENTA DE TECNOIMAGEN (proveedor del RIS/PACS y del soporte).
    Redactá los textos del INFORME DE SERVICIO DE SOPORTE Y USO CLÍNICO del cliente "{cliente}",
    para {publico}.
    TONO: claro, profesional y concreto. Pone en valor el servicio con hechos y cifras; los
    problemas se cuentan con cómo se resolvieron. Frases cortas, sin jerga ni adjetivos vacíos.
    {REGLAS_DE_DATOS}
    {REGLAS_CONTEXTO}
    {VOCABULARIO}
    {contexto_dominio.para_prompt(tipo_reporte)}
    El informe ya trae, armadas por el sistema: cifras clave, tabla por sitio, comparación con el
    período anterior, gráficos por mes, tiempos por sitio y la tabla de temas con sus cantidades.
    Tus textos dan la lectura: no repitas las tablas.

    DATOS DEL PERÍODO, CASOS Y CONTEXTO (tu única fuente):

    {json.dumps(vista_ia(resumen, contexto), ensure_ascii=False, default=str)}
    {INSTRUCCIONES}
    En "meta" poné tipo "{tipo_reporte}", fecha "{datetime.now().strftime('%d/%m/%Y')}" y hospital "{cliente}".
    """


def generar_json(client: genai.Client, resumen: dict[str, Any], contexto: dict[str, Any], cliente: str,
                 tipo_reporte: str, model_name: str) -> dict[str, Any]:
    prompt = construir_prompt(resumen, contexto, cliente, tipo_reporte)
    log.info("Prompt de uso y soporte de %d caracteres (%d casos)", len(prompt), len(resumen["casos"]))
    return _llamar_gemini(client, [prompt], ESQUEMA_USO_SOPORTE, model_name)


# ── cifras (las pone el código) ─────────────────────────────────────────────

_ID = re.compile(r"^C(\d+)$")


def contar_temas(temas: list[dict[str, Any]], total_casos: int) -> tuple[list[dict[str, Any]], list[str]]:
    """
    [{tema, descripcion, casos: ["C1"...]}] -> [{tema, descripcion, casos: n, ids: [...]}],
    ordenados de más a menos casos, más los avisos de control. Un caso repetido cuenta en el
    primer tema; los no asignados van a "Otros".
    """
    avisos, usados, salida = [], set(), []
    for t in temas or []:
        ids = []
        for crudo in t.get("casos") or []:
            m = _ID.match(str(crudo).strip().upper())
            if not m or not 1 <= int(m.group(1)) <= total_casos:
                avisos.append(f"Temas: la IA citó un caso inexistente ({crudo}); se descartó.")
                continue
            cid = f"C{int(m.group(1))}"
            if cid in usados:
                continue
            usados.add(cid)
            ids.append(cid)
        if ids:
            salida.append({"tema": (t.get("tema") or "").strip(), "descripcion": (t.get("descripcion") or "").strip(),
                           "casos": len(ids), "ids": ids})
    faltan = [f"C{i}" for i in range(1, total_casos + 1) if f"C{i}" not in usados]
    if faltan:
        salida.append({"tema": "Otros", "descripcion": "", "casos": len(faltan), "ids": faltan})
        avisos.append(f"Temas: {len(faltan)} caso(s) sin tema asignado por la IA quedaron en \"Otros\".")
    salida.sort(key=lambda t: (t["tema"] == "Otros", -t["casos"]))
    return salida, avisos


def _a_lineas(valor: Any) -> str:
    """Lista de la IA -> texto editable, un ítem por línea."""
    if isinstance(valor, list):
        return "\n".join(str(x).strip() for x in valor if str(x).strip())
    return str(valor or "").strip()


def _json_seguro(obj: Any) -> Any:
    return json.loads(json.dumps(obj, ensure_ascii=False, default=str))


def completar_con_cifras(data: dict[str, Any], resumen: dict[str, Any], peticion: dict[str, Any]) -> dict[str, Any]:
    meta = data.setdefault("meta", {})
    meta["formato"] = "uso_soporte"
    meta["alcance"] = peticion.get("alcance") or "hospital"
    meta["periodo"] = f"{resumen['periodo']['desde']:%d/%m/%Y} al {resumen['periodo']['hasta']:%d/%m/%Y}"
    meta["cliente"] = peticion.get("cliente") or meta.get("hospital")

    temas, avisos = contar_temas(data.get("temas") or [], len(resumen["casos"]))
    data["temas"] = temas

    prev = data.setdefault("preventivo", {})
    for k in ("integracion_seguridad", "infraestructura", "funcionalidades", "capacitacion"):
        prev[k] = _a_lineas(prev.get(k))
    data["propuestas"] = _a_lineas(data.get("propuestas"))

    elaborado = peticion.get("elaborado_por") or {}
    data["portada"] = {
        "cliente": peticion.get("cliente") or meta.get("hospital") or "",
        "sitios": " · ".join(f["nombre"] for f in resumen["sitios"]),
        "elaborado_por": elaborado.get("nombre") or "",
        "cargo": elaborado.get("cargo") or "",
    }
    cifras = {k: v for k, v in resumen.items() if k not in ("casos", "control_calidad")}
    # El detalle mensual por sitio sólo lo usa el control; en el JSON alcanza la serie total.
    cifras["sitios"] = [{k: v for k, v in f.items() if k != "mensual"} for f in resumen["sitios"]]
    data["cifras"] = _json_seguro(cifras)
    data["casos_index"] = _json_seguro([
        {"id": f"C{i}", "sitio": c["sitio"], "fecha": c["creado"], "titulo": c["titulo"],
         "estado": "resuelto" if c.get("completado") else "abierto"}
        for i, c in enumerate(resumen["casos"], 1)])
    data["contexto"] = peticion.get("contexto") or {}
    data["control_calidad"] = (resumen.get("control_calidad") or []) + avisos + revisar_textos(data)
    return data


_PROHIBIDOS = re.compile(
    r"\bAR[A-Z]{0,2}\d{1,3}[A-Z]{2,5}V\b|\bagente\b|logstash|elastic\w*|mssqlserver|\bidrac\b|checkdb"
    r"|\b(?:null|None)\b|\b[a-z]+(?:_[a-z]+)+\b", re.IGNORECASE)


def _textos(data: dict[str, Any]) -> list[tuple[str, str]]:
    prev = data.get("preventivo") or {}
    salida = [("titular", f"{(data.get('titular') or {}).get('destacado', '')} {(data.get('titular') or {}).get('texto', '')}"),
              ("titulo_uso", data.get("titulo_uso") or ""), ("lectura_uso", data.get("lectura_uso") or ""),
              ("lectura_casos", data.get("lectura_casos") or ""), ("propuestas", data.get("propuestas") or "")]
    salida += [(f"preventivo.{k}", v) for k, v in prev.items() if isinstance(v, str)]
    salida += [(f"temas.{t.get('tema')}", t.get("descripcion") or "") for t in data.get("temas") or []]
    return salida


def revisar_textos(data: dict[str, Any]) -> list[str]:
    """Avisos para el revisor: identificadores internos o nombres de campos en los textos."""
    avisos = []
    for donde, texto in _textos(data):
        hallados = sorted({m.group(0) for m in _PROHIBIDOS.finditer(str(texto))})
        if hallados:
            avisos.append(f"El texto ({donde}) menciona: {', '.join(hallados)}. Revisar antes de aprobar.")
    return avisos
