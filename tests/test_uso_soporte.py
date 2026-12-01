"""Informe de servicio de soporte y uso clínico (formato uso_soporte)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from informes_ia import ai_report_uso, casos_csac, render, uso_soporte
from informes_ia.pipeline_real import PipelineReal

INICIO = datetime(2025, 11, 27)
FIN = datetime(2026, 11, 27)          # exclusivo
SITIOS = [{"hospital_id": "PMP1", "nombre": "Policlínico PAMI I", "csac_project_id": "111"},
          {"hospital_id": "PMP2", "nombre": "Policlínico PAMI II", "csac_project_id": "222"},
          {"hospital_id": "PMHBI", "nombre": "H. Ituzaingó (HBI)", "csac_project_id": ""}]


def _bloque(desde: datetime, horas: int, admitidos: int, definitivos: int, almacenados: int) -> dict:
    return {"start_time_extraction": desde.isoformat(), "end_time_extraction": (desde + timedelta(hours=horas)).isoformat(),
            "extraction_interval_hours": horas,
            "ris": [{"equipo": "RX1", "aet": "RX1", "mod": "CR", "admitidos": admitidos, "con_imagen": admitidos,
                     "definitivos": definitivos},
                    {"equipo": "CLIENT", "aet": "CLIENT", "mod": "OT", "admitidos": 999, "definitivos": 999}],
            "pacs": [{"aet": "RX1", "mod": "CR", "almacenados": almacenados},
                     {"aet": "ENT1", "mod": "DOC", "almacenados": 500}]}


class FuenteFalsa:
    """Un bloque de 8 h por día (3 por día = día completo). PMHBI sin datos en feb-2026."""

    def __init__(self):
        self.pedidos = []

    def obtener_uso_crudo(self, hid, inicio, fin):
        self.pedidos.append((hid, inicio, fin))
        ini, f = datetime.fromisoformat(inicio), datetime.fromisoformat(fin)
        filas, d = [], ini
        while d < f:
            if not (hid == "PMHBI" and d.year == 2026 and d.month == 2):
                for h in (0, 8, 16):
                    firmados = 2 if d >= datetime(2026, 6, 1) else 1
                    filas.append((_bloque(d + timedelta(hours=h), 8, 10, firmados, 12), d))
            d += timedelta(days=1)
        # El mismo bloque reenviado por un backfill: no se cuenta dos veces.
        filas.append((_bloque(ini, 8, 10, 1, 12), ini))
        return filas


def _caso(gid, creado, cerrado=None, titulo="No llegan estudios al PACS"):
    return {"gid": gid, "titulo": titulo, "descripcion": "desc", "categorias": {},
            "creado": creado, "cerrado": cerrado, "completado": cerrado is not None}


CASOS = {
    "111": [_caso("a", datetime(2026, 1, 5, 10), datetime(2026, 1, 5, 13)),
            _caso("b", datetime(2026, 7, 2, 9), datetime(2026, 7, 3, 9)),
            _caso("c", datetime(2026, 9, 1, 9))],
    "222": [_caso("d", datetime(2025, 11, 28, 9), datetime(2025, 11, 28, 17), "Firma del informe"),
            _caso("e", datetime(2026, 10, 3, 9), datetime(2026, 10, 3, 11), "Usuario bloqueado")],
}


def test_meses_absorbe_extremos_cortos():
    meses = uso_soporte.meses_del_periodo(INICIO, FIN)
    assert [m.etiqueta for m in meses][0] == "dic 25" and meses[-1].etiqueta == "nov 26"
    assert len(meses) == 12
    assert meses[0].desde == INICIO and meses[-1].hasta == FIN


def test_resumen_cifras():
    casos = {s["hospital_id"]: ([uso_soporte.normalizar_caso(c, s["hospital_id"]) for c in CASOS[s["csac_project_id"]]]
                                if s["csac_project_id"] else None) for s in SITIOS}
    r = uso_soporte.generar_resumen(FuenteFalsa(), SITIOS, INICIO, FIN, casos)
    p1 = r["sitios"][0]
    dias = (FIN - INICIO).days
    # CLIENT y DOC excluidos; el bloque repetido no suma.
    assert p1["admitidos"] == 3 * 10 * dias
    assert p1["almacenados"] == 3 * 12 * dias
    assert p1["casos"] == 3 and p1["tiempos"]["resueltos"] == 2 and p1["tiempos"]["menos_24h_pct"] == 50
    assert p1["casos_por_mil"] == round(1000 * 3 / p1["admitidos"], 1)
    hbi = r["sitios"][2]
    assert hbi["casos"] is None
    assert hbi["faltantes"]["sin_datos"] == ["2026-02"]
    assert any("Ituzaingó" in n["texto"] and "febrero" in n["texto"] for n in r["notas_datos"])
    assert any("sin proyecto CSAC" in a for a in r["control_calidad"])
    t = r["totales"]
    assert t["casos"] == 5 and t["tiempos"]["mediana_horas"] == 5.5
    # casos cada 1.000 admisiones sólo sobre los sitios con casos
    assert t["casos_por_mil"] == round(1000 * 5 / (p1["admitidos"] + r["sitios"][1]["admitidos"]), 1)
    assert r["serie_mensual"][0]["casos"] == 1          # el caso del 28/11 va a "dic 25"
    a, b, mult = r["tramos"]
    assert b["firmados"] > a["firmados"] and mult["firmados_multiplicado_por"] is not None
    assert r["sitios"][0]["variacion_admitidos"]["texto"] == "+0 %"


def test_contar_temas_descarta_inventados_y_completa_otros():
    temas, avisos = ai_report_uso.contar_temas(
        [{"tema": "PACS", "descripcion": "x", "casos": ["C1", "c2", "C9"]},
         {"tema": "Usuarios", "descripcion": "y", "casos": ["C2", "C3"]}], 5)
    assert [(t["tema"], t["casos"]) for t in temas] == [("PACS", 2), ("Usuarios", 1), ("Otros", 2)]
    assert any("C9" in a for a in avisos) and any("Otros" in a for a in avisos)


class _TasksApi:
    def __init__(self, tareas):
        self.tareas, self.opts = tareas, None

    def get_tasks_for_project(self, gid, opts):
        self.opts = opts
        return iter(self.tareas)


def test_casos_csac_filtra_automaticos_y_fechas():
    api = _TasksApi([
        {"gid": "1", "name": "Caso con DNI 30123456", "notes": "llamar al 0261 4123456", "completed": True,
         "created_at": "2026-03-01T13:00:00.000Z", "completed_at": "2026-03-01T15:00:00.000Z",
         "custom_fields": [{"name": "Tipo", "type": "enum", "display_value": "Pedido"}]},
        {"gid": "2", "name": "Alerta", "notes": "INCIDENTE DETECTADO - TECNOMONITOR\n...", "completed": False,
         "created_at": "2026-03-02T13:00:00.000Z"},
        {"gid": "3", "name": "Viejo", "notes": "", "completed": False, "created_at": "2025-01-02T13:00:00.000Z"},
    ])
    casos = casos_csac.casos_csac(None, "999", INICIO, FIN, tasks_api=api)
    assert [c["gid"] for c in casos] == ["1"]
    assert casos[0]["creado"] == datetime(2026, 3, 1, 10, 0)          # UTC -> Buenos Aires
    assert "30123456" not in casos[0]["titulo"] and "4123456" not in casos[0]["descripcion"]
    assert casos[0]["categorias"] == {"Tipo": "Pedido"}
    assert api.opts["completed_since"].startswith("2025-11-27T03:00:00")


def test_casos_csac_error_no_es_cero():
    class Rota:
        def get_tasks_for_project(self, *a, **k):
            raise RuntimeError("401")
    with pytest.raises(casos_csac.ErrorAsana):
        casos_csac.casos_csac(None, "999", INICIO, FIN, tasks_api=Rota())


RESPUESTA_IA = {
    "meta": {"tipo": "cliente", "fecha": "01/12/2026", "hospital": "PAMI"},
    "titular": {"destacado": "Con el mismo volumen de pacientes, los informes firmados se duplicaron.",
                "texto": "Las admisiones se mantuvieron estables."},
    "titulo_uso": "La demanda de soporte acompañó la adopción del informe digital",
    "lectura_uso": "Los informes se multiplicaron en la segunda mitad.",
    "lectura_casos": "La mayor demanda coincidió con la puesta en marcha de integraciones.",
    "temas": [{"tema": "Imágenes y PACS", "descripcion": "Estudios que no llegaban.", "casos": ["C2", "C3"]},
              {"tema": "Usuarios y accesos", "descripcion": "Bloqueos de cuentas.", "casos": ["C5"]}],
    "preventivo": {"monitoreo": "Se supervisan los servidores.", "integracion_seguridad": ["Encriptación TLS"],
                   "infraestructura": [], "funcionalidades": ["Alta del mamógrafo"], "capacitacion": ["Usuarios nuevos"]},
    "propuestas": ["Continuidad ante cortes: procedimiento de contingencia",
                   "Pendientes en curso: | Portal de Pacientes: autorización final | Consolidar integraciones"],
}


class _ClienteFalso:
    def __init__(self):
        self.prompts = []
        self.models = SimpleNamespace(generate_content=self._generar)

    def _generar(self, model, contents, config):
        self.prompts.append(contents[0])
        return SimpleNamespace(text=json.dumps(RESPUESTA_IA), model_version="m")


def _pipeline(monkeypatch):
    monkeypatch.setattr(casos_csac, "casos_csac",
                        lambda token, gid, ini, fin, **k: [c for c in CASOS[gid] if ini <= c["creado"] < fin])
    settings = SimpleNamespace(gemini_api_key="x", gemini_model_json="m", database_url=None, asana_access_token="t",
                               zona_horaria="America/Argentina/Buenos_Aires", anonimizar_asana=True)
    cliente = _ClienteFalso()
    return PipelineReal(settings, client=cliente, fuente=FuenteFalsa()), cliente


PETICION = {"formato": "uso_soporte", "alcance": "grupo", "hospital_id": "GRUPO-1", "cliente": "PAMI",
            "grupo": {"id": 1, "nombre": "PAMI", "hospital_ids": [s["hospital_id"] for s in SITIOS]},
            "sitios": SITIOS, "fecha_inicio": "2025-11-27 00:00:00", "fecha_fin": "2026-11-26 23:59:59",
            "tipo_reporte": "cliente",
            "contexto": {"cliente": "Corte general de la red de PAMI el 29/10.", "sitios": {}, "pedido": ""},
            "elaborado_por": {"nombre": "Ernesto Ridel", "cargo": "Project Manager"}}


def test_pipeline_completo_y_html(monkeypatch):
    pipe, cliente = _pipeline(monkeypatch)
    ctx = pipe.preparar_contexto(PETICION)
    data = pipe.generador_ia(ctx)
    assert "Corte general de la red de PAMI" in cliente.prompts[0]
    assert '"id": "C5"' in cliente.prompts[0]
    assert data["meta"]["formato"] == "uso_soporte"
    assert [t["casos"] for t in data["temas"]] == [2, 1, 2]           # C1 y C4 a "Otros"
    assert data["preventivo"]["integracion_seguridad"] == "Encriptación TLS"
    assert data["portada"]["elaborado_por"] == "Ernesto Ridel"
    json.dumps(data)                                                   # se puede guardar
    assert pipe.generar_grafico_png(PETICION) is None
    html = render.renderizar_html(data)
    for texto in ("SERVICIO DE SOPORTE", "CLIENTE: PAMI", "en los tres sitios", "Policlínico PAMI II",
                  "Imágenes y PACS", "Propuestas para 2027", "Portal de Pacientes:", "<svg", "febrero"):
        assert texto in html, texto
    # El borrador editado (listas como texto, un tema borrado) sigue renderizando.
    data["temas"] = data["temas"][:1]
    data["propuestas"] = ""
    data["preventivo"]["capacitacion"] = ""
    assert "Propuestas para" not in render.renderizar_html(data)


def test_revisar_textos_avisa_identificadores():
    avisos = ai_report_uso.revisar_textos({"titular": {"destacado": "La VM ARP19APPV y el agente", "texto": ""}})
    assert avisos and "ARP19APPV" in avisos[0]


def test_llamada_a_gemini_con_tope_de_tiempo():
    from informes_ia import ai_report
    vistos = []

    class Cliente:
        models = SimpleNamespace(generate_content=lambda model, contents, config: (
            vistos.append(config), SimpleNamespace(text="{}", model_version="m"))[1])
    ai_report._llamar_gemini(Cliente(), ["x"], {"type": "object"}, "m")
    assert vistos[0].http_options.timeout == ai_report.TIMEOUT_GEMINI_S * 1000


def test_proyecto_compartido_se_rechaza(monkeypatch):
    from informes_ia import pipeline_real
    pipe, _ = _pipeline(monkeypatch)
    repetido = {**PETICION, "sitios": [{**SITIOS[0]}, {**SITIOS[1], "csac_project_id": "111"}]}
    with pytest.raises(pipeline_real.SinDatos, match="más de un sitio"):
        pipe.preparar_contexto(repetido)
    monkeypatch.setattr(pipeline_real, "MAX_CASOS_SITIO", 2)
    with pytest.raises(pipeline_real.SinDatos, match="proyecto compartido"):
        pipe.preparar_contexto(PETICION)


def test_modelo_de_respaldo_si_el_principal_esta_saturado(monkeypatch):
    from google.genai import errors as genai_errors
    from informes_ia import ai_report
    monkeypatch.setenv("GEMINI_MODEL_RESPALDO", "respaldo-1, principal ,respaldo-2")
    usados = []

    def generar(model, contents, config):
        usados.append(model)
        if model != "respaldo-2":
            raise genai_errors.APIError(503, {"error": {"code": 503, "status": "UNAVAILABLE", "message": "high demand"}})
        return SimpleNamespace(text="{}", model_version="respaldo-2-001")

    cliente = SimpleNamespace(models=SimpleNamespace(generate_content=generar))
    data = ai_report._llamar_gemini(cliente, ["x"], {"type": "object"}, "principal")
    assert usados == ["principal", "respaldo-1", "respaldo-2"]
    assert data["meta"]["modelo"] == "respaldo-2-001"

    monkeypatch.setenv("GEMINI_MODEL_RESPALDO", "")
    usados.clear()
    with pytest.raises(ai_report.ErrorAPIGemini, match="principal"):
        ai_report._llamar_gemini(cliente, ["x"], {"type": "object"}, "principal")
    assert usados == ["principal"]
