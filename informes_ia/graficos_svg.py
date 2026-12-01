"""
Gráficos del informe de uso y soporte como SVG en línea (WeasyPrint los dibuja como vector).

Se generan al renderizar, desde las cifras guardadas en el JSON del informe: editar el
borrador o cambiar el diseño no necesita volver a leer la base ni llamar a la IA.
"""
from __future__ import annotations

import math
from html import escape

AZUL_OSCURO = "#0d3b8c"
AZUL = "#1565c0"
AZUL_MEDIO = "#2e86de"
AZUL_CLARO = "#5dade2"
CELESTE = "#a9d4f5"
ROJO = "#c0392b"
GRIS = "#5f6b7a"
GRILLA = "#d5dbe3"
PALETA_SITIOS = [AZUL_OSCURO, AZUL, AZUL_MEDIO, AZUL_CLARO, CELESTE, "#7fb3d5", "#1b4f72", "#85c1e9"]

FUENTE = "font-family:Liberation Sans,Arial,Helvetica,sans-serif"


def miles(n) -> str:
    """12345 -> '12.345' (formato argentino)."""
    if n is None:
        return "s/d"
    return f"{int(round(n)):,}".replace(",", ".")


def _tope(valor: float) -> tuple[float, float]:
    """Máximo 'redondo' del eje y su paso (5 divisiones)."""
    if valor <= 0:
        return 5, 1
    paso_bruto = valor / 5
    mag = 10 ** math.floor(math.log10(paso_bruto))
    for m in (1, 2, 2.5, 5, 10):
        if m * mag >= paso_bruto:
            paso = m * mag
            break
    return paso * 5, paso


def _svg(ancho: int, alto: int, cuerpo: list[str]) -> str:
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {ancho} {alto}" width="100%" '
            f'style="{FUENTE}">' + "".join(cuerpo) + "</svg>")


def barras_y_linea(etiquetas: list[str], barras: list[int], linea: list[int], titulo_barras: str,
                   titulo_linea: str, corte: int | None = None) -> str:
    """Barras (eje izquierdo) + línea con puntos (eje derecho). `corte`: desde qué barra van oscuras."""
    W, H, izq, der, arr, aba = 680, 250, 58, 50, 30, 34
    n = max(len(etiquetas), 1)
    ancho_util, alto_util = W - izq - der, H - arr - aba
    tope_b, paso_b = _tope(max(barras or [0]))
    tope_l, paso_l = _tope(max(linea or [0]))
    col = ancho_util / n
    c = [f'<text x="{izq + 15}" y="14" font-size="10" fill="{GRIS}">{escape(titulo_barras)}</text>',
         f'<text x="{W - der - 5}" y="14" font-size="10" fill="{ROJO}" text-anchor="end">{escape(titulo_linea)}</text>']
    for i in range(6):
        y = arr + alto_util - alto_util * i / 5
        c.append(f'<line x1="{izq}" x2="{W - der}" y1="{y:.1f}" y2="{y:.1f}" stroke="{GRILLA}" stroke-dasharray="3,3"/>')
        c.append(f'<text x="{izq - 6}" y="{y + 3:.1f}" font-size="9" fill="{GRIS}" text-anchor="end">{miles(paso_b * i)}</text>')
        c.append(f'<text x="{W - der + 6}" y="{y + 3:.1f}" font-size="9" fill="{ROJO}">{miles(paso_l * i)}</text>')
    puntos = []
    for i, (et, b, l) in enumerate(zip(etiquetas, barras, linea)):
        x = izq + col * i
        h = alto_util * b / tope_b if tope_b else 0
        color = AZUL_MEDIO if corte is not None and i >= corte else CELESTE
        c.append(f'<rect x="{x + col * 0.22:.1f}" y="{arr + alto_util - h:.1f}" width="{col * 0.56:.1f}" '
                 f'height="{h:.1f}" fill="{color}"/>')
        c.append(f'<text x="{x + col / 2:.1f}" y="{H - aba + 16}" font-size="9" fill="{GRIS}" '
                 f'text-anchor="middle">{escape(et)}</text>')
        puntos.append((x + col / 2, arr + alto_util - alto_util * l / tope_l if tope_l else arr + alto_util))
    if puntos:
        c.append(f'<polyline points="{" ".join(f"{x:.1f},{y:.1f}" for x, y in puntos)}" fill="none" '
                 f'stroke="{ROJO}" stroke-width="1.8"/>')
        c += [f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.4" fill="#fff" stroke="{ROJO}" stroke-width="1.6"/>'
              for x, y in puntos]
    return _svg(W, H, c)


def barras_con_promedios(etiquetas: list[str], valores: list[int], corte: int | None,
                         promedios: tuple[float, float] | None) -> str:
    """Barras con su valor arriba y el promedio de cada tramo como línea punteada."""
    W, H, izq, der, arr, aba = 680, 220, 20, 20, 34, 30
    n = max(len(etiquetas), 1)
    ancho_util, alto_util = W - izq - der, H - arr - aba
    tope = max(max(valores or [0]) * 1.12, 1)
    col = ancho_util / n
    c = []
    for i in range(1, 4):
        y = arr + alto_util * i / 4
        c.append(f'<line x1="{izq}" x2="{W - der}" y1="{y:.1f}" y2="{y:.1f}" stroke="{GRILLA}" stroke-width="0.6"/>')
    for i, (et, v) in enumerate(zip(etiquetas, valores)):
        x = izq + col * i
        h = alto_util * v / tope
        color = AZUL if corte is not None and i >= corte else CELESTE
        c.append(f'<rect x="{x + col * 0.2:.1f}" y="{arr + alto_util - h:.1f}" width="{col * 0.6:.1f}" '
                 f'height="{h:.1f}" fill="{color}"/>')
        c.append(f'<text x="{x + col / 2:.1f}" y="{arr + alto_util - h - 5:.1f}" font-size="10" font-weight="bold" '
                 f'fill="#333" text-anchor="middle">{v}</text>')
        c.append(f'<text x="{x + col / 2:.1f}" y="{H - aba + 16}" font-size="9" fill="{GRIS}" '
                 f'text-anchor="middle">{escape(et)}</text>')
    c.append(f'<line x1="{izq}" x2="{W - der}" y1="{arr + alto_util}" y2="{arr + alto_util}" stroke="{GRIS}" stroke-width="0.8"/>')
    if promedios and corte:
        for (a, b), prom in (((0, corte), promedios[0]), ((corte, n), promedios[1])):
            y = arr + alto_util - alto_util * prom / tope
            c.append(f'<line x1="{izq + col * a + 4:.1f}" x2="{izq + col * b - 4:.1f}" y1="{y:.1f}" y2="{y:.1f}" '
                     f'stroke="{GRIS}" stroke-width="1.2" stroke-dasharray="6,4"/>')
    return _svg(W, H, c)


def dona(valores: list[int], total_texto: str, colores: list[str] | None = None) -> str:
    """Dona con el total en el centro."""
    colores = colores or PALETA_SITIOS
    W = H = 200
    cx = cy = 100
    r_ext, r_int = 92, 58
    total = sum(v for v in valores if v) or 1
    c, angulo = [], -math.pi / 2
    for i, v in enumerate(valores):
        if not v:
            continue
        frac = v / total
        if frac >= 0.9999:
            c.append(f'<circle cx="{cx}" cy="{cy}" r="{(r_ext + r_int) / 2}" fill="none" '
                     f'stroke="{colores[i % len(colores)]}" stroke-width="{r_ext - r_int}"/>')
            break
        fin = angulo + 2 * math.pi * frac
        grande = 1 if frac > 0.5 else 0
        p = [(cx + r_ext * math.cos(angulo), cy + r_ext * math.sin(angulo)),
             (cx + r_ext * math.cos(fin), cy + r_ext * math.sin(fin)),
             (cx + r_int * math.cos(fin), cy + r_int * math.sin(fin)),
             (cx + r_int * math.cos(angulo), cy + r_int * math.sin(angulo))]
        c.append(f'<path d="M{p[0][0]:.2f},{p[0][1]:.2f} A{r_ext},{r_ext} 0 {grande} 1 {p[1][0]:.2f},{p[1][1]:.2f} '
                 f'L{p[2][0]:.2f},{p[2][1]:.2f} A{r_int},{r_int} 0 {grande} 0 {p[3][0]:.2f},{p[3][1]:.2f} Z" '
                 f'fill="{colores[i % len(colores)]}" stroke="#fff" stroke-width="1.5"/>')
        angulo = fin
    c.append(f'<text x="{cx}" y="{cy - 8}" font-size="11" font-weight="bold" fill="{GRIS}" text-anchor="middle" '
             f'letter-spacing="1">TOTAL</text>')
    c.append(f'<text x="{cx}" y="{cy + 18}" font-size="24" font-weight="bold" fill="#2c3e50" '
             f'text-anchor="middle">{escape(total_texto)}</text>')
    return _svg(W, H, c)
