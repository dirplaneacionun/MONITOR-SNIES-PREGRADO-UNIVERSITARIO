"""
Prueba de punta a punta del Dashboard (docs/) con Chrome sin interfaz.

Interactúa con cada control (clics reales sobre filtros, selector de fechas, buscador, encabezados de tabla,
paginación, selector CINE, exportación, navegación y filtros guardados en la dirección) y compara lo que muestra cada componente con un cálculo
independiente hecho en Python sobre los mismos datos. También verifica la coherencia de los datos generados
(docs/data) con los archivos fuente (Historico/, Novedades/).

Ejecución (requiere Google Chrome y las dependencias de requirements.txt):
    python tests/e2e_dashboard.py            # todas las pruebas
    python tests/e2e_dashboard.py --rapida   # una muestra de opciones por filtro
"""

from __future__ import annotations

import argparse
import base64
import datetime
import functools
import http.server
import io
import json
import math
import os
import re
import sys
import threading
import time
import unicodedata
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
from pathlib import Path

import warnings

import openpyxl
import pandas as pd
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
sys.path.insert(0, str(ROOT / "Scripts"))
import catalogos  # noqa: E402
import historico as historico_fuente  # noqa: E402

RESULTADOS: list[tuple[str, bool, str]] = []
warnings.filterwarnings("ignore", message="Workbook contains no default style", category=UserWarning)   # el .xlsx del Dashboard no define estilo base


def verificar(nombre: str, ok: bool, detalle: str = "") -> bool:
    """Registra y muestra el resultado de una verificación; retorna True si se cumplió."""
    RESULTADOS.append((nombre, bool(ok), detalle))
    if not ok:
        print(f"  FALLA · {nombre} · {detalle}", flush=True)
    return ok


# ── Datos de referencia ───────────────────────────────────────────────────────

def leer_js(nombre):
    """Contenido (JSON) de un archivo de datos del Dashboard, sin el envoltorio window.SNIES."""
    texto = (DOCS / "data" / nombre).read_text(encoding="utf-8")
    return json.loads(texto[texto.index("]=") + 2:].rstrip().rstrip(";"))


def decodificar(t):
    """Tabla columnar de los archivos de datos → DataFrame, con las columnas derivadas del Dashboard."""
    datos = {}
    for c in t["columnas"]:
        d = t["datos"][c]
        datos[c] = d if isinstance(d, list) else [d["d"][i] for i in d["i"]]
    df = pd.DataFrame(datos)
    return derivar(df)


def derivar(df):
    """
    Agrega el grupo de universidades (_GU) y la modalidad agrupada (_MG), igual que el Dashboard. También el texto de búsqueda
    normalizado (_B) y, en Modificados, los tipos de cambio (_TC) y el par [anterior, nuevo] de cada tipo (_CB).
    """
    df["_GU"] = df["CODIGO_INSTITUCION_PADRE"].map(catalogos.grupo_universidad)   # grupos por institución padre
    df["_MG"] = df["MODALIDAD"].map(catalogos.modalidad_grupo)
    df["_B"] = texto_busqueda(df)
    if "CAMBIO_DETECTADO" in df.columns:   # un registro de Modificados reúne todos los cambios de un programa en una ejecución
        df["_TC"] = df["CAMBIO_DETECTADO"].map(catalogos.tipos_de_cambio)
        df["_CB"] = df["CAMBIO_DETECTADO"].map(lambda x: {c[0]: (c[1], c[2]) for c in catalogos.separar_cambios(x)})
    return df


def norm_js(s):
    """Igual que normalizar() del Dashboard: quita tildes y pasa a mayúsculas (conserva la Ñ como N)."""
    s = "" if s is None or (isinstance(s, float) and pd.isna(s)) else str(s)
    return "".join(ch for ch in unicodedata.normalize("NFD", s) if not unicodedata.combining(ch)).upper()


CAMPOS_BUSQUEDA = ["NOMBRE_DEL_PROGRAMA", "NOMBRE_INSTITUCION", "CODIGO_SNIES_DEL_PROGRAMA", "CODIGO_INSTITUCION_PADRE"]
BUSCADOR = "Buscar por Programa, Institución o Código"
MAX_BUSQUEDA = 200   # largo máximo del texto buscado
INVISIBLES = re.compile(r"[\u0000-\u001f\u007f-\u009f\u00ad\u200b-\u200f\u2028-\u202e\u2060-\u2064\ufeff]")


def codigo_texto(v):
    """Código como lo escribe el usuario: sin decimales ('1713' y no '1713.0')."""
    try:
        return str(int(float(v)))
    except (TypeError, ValueError):
        return str(v)


@functools.lru_cache(maxsize=None)
def norm_busqueda(s):
    """Igual que normalizarBusqueda() del Dashboard: minúsculas, sin tildes (la Ñ cuenta como N) y espacios colapsados."""
    s = "" if s is None or (isinstance(s, float) and pd.isna(s)) else str(s)
    s = "".join(ch for ch in unicodedata.normalize("NFD", s) if not unicodedata.combining(ch)).lower()
    return re.sub(r"\s+", " ", INVISIBLES.sub(" ", s)).strip()


def texto_busqueda(df):
    """Texto de búsqueda de cada registro: programa, institución y códigos del programa y de la institución padre, normalizado."""
    def celda(v, codigo):
        if v is None or (isinstance(v, float) and pd.isna(v)):
            return ""
        return codigo_texto(v) if codigo else str(v)
    columnas = [[celda(v, c.startswith("CODIGO")) for v in df[c]] for c in CAMPOS_BUSQUEDA]
    return [norm_busqueda(" ".join(fila)) for fila in zip(*columnas)]


# Rangos de variación porcentual del costo de matrícula (límite inferior incluido y superior excluido; el último de las
# reducciones incluye el 100 %). None = sin límite superior.
RANGOS_COSTO_AUMENTO = [(0, 2), (2, 5), (5, 6), (6, 8), (8, 10), (10, 20), (20, 50), (50, None)]
RANGOS_COSTO_REDUCCION = [(0, 2), (2, 5), (5, 10), (10, 20), (20, 30), (30, 50), (50, 75), (75, 100)]


def rango_costo(anterior, nuevo):
    """
    ("aumentos" o "reducciones", índice del rango) de una variación del costo de matrícula, con fracciones exactas, o None si no
    tiene variación porcentual (costo anterior no positivo, nuevo negativo o sin cambio). Independiente del código del Dashboard.
    """
    a, b = Fraction(anterior), Fraction(nuevo)
    if a <= 0 or b < 0 or a == b:
        return None
    sube = b > a
    pct = abs(b - a) / a * 100
    rangos = RANGOS_COSTO_AUMENTO if sube else RANGOS_COSTO_REDUCCION
    for i, (desde, hasta) in enumerate(rangos):
        ultimo_reduccion = not sube and i == len(rangos) - 1
        if pct >= desde and (hasta is None or pct < hasta or (ultimo_reduccion and pct <= hasta)):
            return ("aumentos" if sube else "reducciones", i)
    return None


def par_numerico(par):
    """(anterior, nuevo) como números si ambos valores del cambio lo son (como numeros() del Dashboard); si no, None."""
    if not par or any(str(x).strip() == "" for x in par):
        return None
    try:
        a, b = (float(x) for x in par)
    except ValueError:
        return None
    return (a, b) if math.isfinite(a) and math.isfinite(b) else None


C = leer_js("comun.js")
NOV = {t: decodificar(leer_js(f"{t}.js")) for t in ("nuevos", "modificados", "inactivos")}
for _t, _df in NOV.items():
    _df["FECHA_DE_OBTENCION"] = _df["FECHA_DE_OBTENCION"].astype(str)


@functools.lru_cache(maxsize=1)
def _historico_completo():
    """Histórico de Historico/ con la misma unificación de variantes de departamento y municipio del Dashboard."""
    h = historico_fuente.leer()
    h["FECHA_DE_OBTENCION"] = pd.to_datetime(h["FECHA_DE_OBTENCION"]).dt.strftime("%Y-%m-%d")
    for col in ("DEPARTAMENTO_OFERTA_PROGRAMA", "MUNICIPIO_OFERTA_PROGRAMA"):
        conteo = pd.concat([h[col]] + [NOV[t][col] for t in NOV if col in NOV[t]]).value_counts()
        canonica = {}
        for valor in conteo.index:   # de más a menos frecuente
            canonica.setdefault(re.sub(r"[^A-Z0-9Ñ]", "", str(valor)), valor)
        h[col] = h[col].map(lambda v: v if v is None or (isinstance(v, float) and pd.isna(v))
                            else canonica.get(re.sub(r"[^A-Z0-9Ñ]", "", str(v)), v))
    return derivar(h)


@functools.lru_cache(maxsize=None)
def historico(fecha):
    """Programas activos del histórico en la ejecución `fecha` (AAAA-MM-DD)."""
    h = _historico_completo()
    return h[h["FECHA_DE_OBTENCION"] == fecha]


CAMPOS = {
    "divisiones": "DIVISION_UNINORTE", "cine": "CINE_F_2013_AC_CAMPO_ESPECIFIC", "programas": "_PL",
    "departamentos": "DEPARTAMENTO_OFERTA_PROGRAMA", "modalidades": "_MG",
    "sectores": "SECTOR", "cambios": "_TC",
}
CINE_MAX = 10   # máximo de campos de CINE específico que muestra la gráfica
PROG_MAPA = {}   # código SNIES → opción del filtro de programas (nombre del programa) de la página que se prueba


def usar_mapa_programas(frames):
    """Opción del filtro de programas de cada código SNIES (su nombre más reciente, sin universidad), como en el Dashboard."""
    cols = ["CODIGO_SNIES_DEL_PROGRAMA", "NOMBRE_DEL_PROGRAMA", "NOMBRE_INSTITUCION", "FECHA_DE_OBTENCION"]
    todo = pd.concat([f[cols].fillna("").astype(str) for f in frames], ignore_index=True)
    todo = todo.assign(_i=range(len(todo))).sort_values(["FECHA_DE_OBTENCION", "_i"]).drop_duplicates("CODIGO_SNIES_DEL_PROGRAMA", keep="last")
    limpio = lambda s: re.sub(r"[\s-]+$", "", s)  # noqa: E731
    PROG_MAPA.clear()
    PROG_MAPA.update({c: limpio(n) for c, n in zip(todo.CODIGO_SNIES_DEL_PROGRAMA, todo.NOMBRE_DEL_PROGRAMA)})


def filtrar(df, filtro, busqueda=None, campos_busqueda=(), omitir=None):
    """
    Aplica la misma regla que el Dashboard. `filtro` = {'clave': valor}; valor: una opción (solo esa), ("excepto", v),
    ("varios", [v...]); para universidades: ("grupo", g), ("codigo", c), ("codigos", [c...]), ("excepto_codigos", [c...]).
    Los registros sin valor en el campo no cumplen un filtro con selección (igual que el Dashboard). El filtro de cambios es
    de valores múltiples: un registro pasa si alguno de sus tipos de cambio está elegido. La búsqueda es parcial: cada palabra
    debe estar en el nombre del programa, el de la institución o los códigos (texto `_B`, sin tildes ni mayúsculas).
    `campos_busqueda` se conserva por compatibilidad. `omitir` ignora un filtro (o "buscar").
    """
    m = pd.Series(True, index=df.index)
    for clave, valor in filtro.items():
        if clave == omitir:
            continue
        if clave == "universidades":
            tipo, v = valor
            codigos = df["CODIGO_INSTITUCION_PADRE"].astype(float)
            if tipo == "grupo":
                m &= df["_GU"] == v
            elif tipo == "codigo":
                m &= codigos == float(v)
            elif tipo == "codigos":
                m &= codigos.isin([float(c) for c in v])
            else:   # excepto_codigos
                m &= ~codigos.isin([float(c) for c in v])
            continue
        if clave == "cambios":
            if isinstance(valor, tuple):
                tipo, v = valor
                elegidos = {str(x) for x in v} if tipo == "varios" else None
                ok = (lambda ts, e=elegidos: any(x in e for x in ts)) if elegidos is not None else (lambda ts, o=str(v): any(x != o for x in ts))
            else:
                ok = lambda ts, o=str(valor): o in ts   # noqa: E731
            m &= df["_TC"].map(ok).astype(bool)
            continue
        col = df["CODIGO_SNIES_DEL_PROGRAMA"].astype(str).map(PROG_MAPA) if clave == "programas" else df[CAMPOS[clave]]
        con_valor = col.notna() & (col.astype(str) != "")
        if isinstance(valor, tuple):
            tipo, v = valor
            m &= con_valor & ((col.astype(str) != str(v)) if tipo == "excepto" else col.astype(str).isin([str(x) for x in v]))
        else:
            m &= col.astype(str) == str(valor)
    if busqueda and omitir != "buscar":
        for palabra in norm_busqueda(str(busqueda)[:MAX_BUSQUEDA]).split():
            m &= df["_B"].str.contains(palabra, regex=False)
    return df[m]


def disponibles_esperados(frames, filtro, busqueda, clave, fechas=None):
    """
    Valores que debe ofrecer el filtro `clave`: los de los registros que cumplen todos los demás filtros, la búsqueda y
    las fechas elegidas (para el filtro de fechas, las fechas de esos registros). `frames`: fuentes de la página.
    """
    valores = set()
    for df in frames:
        sub = filtrar(df, filtro, busqueda, CAMPOS_BUSQUEDA, omitir=clave)
        if fechas is not None and clave != "fechas":
            sub = sub[sub.FECHA_DE_OBTENCION.astype(str).isin(list(fechas))]
        if clave == "fechas":
            valores |= set(sub.FECHA_DE_OBTENCION.astype(str))
        elif clave == "universidades":
            valores |= {str(int(c)) for c in sub.CODIGO_INSTITUCION_PADRE.dropna()}
        elif clave == "programas":
            valores |= set(sub.CODIGO_SNIES_DEL_PROGRAMA.astype(str).map(PROG_MAPA).dropna())
        elif clave == "cambios":
            valores |= {x for ts in sub["_TC"] for x in ts}
        else:
            col = sub[CAMPOS[clave]]
            valores |= {str(v) for v in col[col.notna() & (col.astype(str) != "")]}
    return valores


# ── Navegador ─────────────────────────────────────────────────────────────────

class _ManejadorSilencioso(http.server.SimpleHTTPRequestHandler):
    """Sirve docs/ sin escribir cada solicitud en la consola (solo se informan las fallas de las pruebas)."""

    def log_message(self, *args, **kwargs):
        """Sin registro de solicitudes en la consola."""
        pass

    def handle(self):
        """Ignora las conexiones que el navegador cierra antes de recibir la respuesta."""
        try:
            super().handle()
        except (ConnectionResetError, BrokenPipeError):   # Chrome cierra conexiones abiertas al navegar: no es una falla
            pass


def servidor():
    """Servidor HTTP local de docs/ en un puerto libre."""
    manejador = functools.partial(_ManejadorSilencioso, directory=str(DOCS))
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), manejador)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def navegador():
    """Chrome sin interfaz con registro de la consola del navegador."""
    o = webdriver.ChromeOptions()
    o.add_argument("--headless=new")
    o.add_argument("--window-size=1400,1000")
    o.add_argument("--no-sandbox")              # contenedores de integración continua (GitHub Actions)
    o.add_argument("--disable-dev-shm-usage")   # memoria compartida reducida de los contenedores
    o.set_capability("goog:loggingPrefs", {"browser": "ALL"})
    return webdriver.Chrome(service=_servicio_chromedriver(), options=o)


def _servicio_chromedriver():
    """
    Controlador de Chrome que coincide con el navegador instalado. Selenium prefiere un chromedriver que encuentre en el
    PATH aunque sea de otra versión (en GitHub Actions, la acción de Chrome dejó el 160 con Chrome 157): en integración
    continua (CI) se usa el que descarga webdriver-manager para la versión del navegador, o el indicado en
    CHROMEDRIVER_PATH. Fuera de Actions, Selenium elige solo.
    """
    ruta = os.environ.get("CHROMEDRIVER_PATH", "")
    if ruta and Path(ruta).exists():
        return Service(executable_path=ruta)
    if os.environ.get("CI"):
        from webdriver_manager.chrome import ChromeDriverManager
        return Service(ChromeDriverManager().install())
    return Service()


class Pagina:
    """Página del Dashboard abierta en el navegador de pruebas: ejecuta JavaScript, abre filtros y lee su estado."""
    def __init__(self, d, base, nombre):
        self.d, self.nombre = d, nombre
        t0 = time.time()
        d.get(f"{base}/{nombre}")
        self.esperar_listo()
        self.carga = time.time() - t0

    def js(self, codigo, *args):
        """Ejecuta JavaScript en la página y retorna su resultado."""
        return self.d.execute_script(codigo, *args)

    def esperar_listo(self, limite=60):
        """Espera a que la página termine de cargar (filtros y tabla listos) o lanza TimeoutError."""
        fin = time.time() + limite
        while time.time() < fin:
            # Páginas con tabla (Nuevos, Modificados, Inactivos): lista la tabla. Inicio: lista la barra de filtros.
            if self.js("return !!document.querySelector('.filtros') && (document.getElementById('tabla') "
                       "? !!document.querySelector('#tabla [data-n]') && document.querySelector('#tabla [data-n]').textContent !== '' "
                       ": !!(document.querySelector('.conteo-filtro') || {}).textContent)"):
                time.sleep(0.15)
                return
            time.sleep(0.1)
        raise TimeoutError(f"{self.nombre}: la página no terminó de cargar")

    def boton(self, indice):
        """Botón del filtro desplegable en la posición `indice` de la barra de filtros."""
        return self.d.find_elements(By.CSS_SELECTOR, ".filtros .ms > .ms-btn")[indice]

    def abrir(self, indice):
        """Abre el filtro desplegable `indice` (cierra los demás)."""
        self.cerrar()
        self.boton(indice).click()

    def cerrar(self):
        """Cierra los desplegables abiertos con la tecla Escape."""
        self.d.find_element(By.TAG_NAME, "body").send_keys(Keys.ESCAPE)

    def errores(self):
        """Errores graves de la consola del navegador (se ignora el favicon)."""
        return [l["message"] for l in self.d.get_log("browser") if l["level"] == "SEVERE" and "favicon" not in l["message"]]

    def estado(self):
        """Valores visibles de la página: indicadores, tablas, conteos y datos de las gráficas."""
        return self.js("""
            const t = (id) => (document.getElementById(id) || {}).textContent || null;
            const num = (s) => s == null ? null : Number(String(s).replace(/\\./g, '').replace(/[^0-9-]/g, ''));
            const g = (id) => { const e = document.getElementById(id); return e && e.data ? e.data : null; };
            const ultimo = (tr) => tr.y[tr.y.length - 1];
            const out = {
              total: num(t('total')), activos: num(t('k-activos')), activos_sub: t('k-activos-s'), nuevos: num(t('k-nuevos')), modificados: num(t('k-modificados')),
              inactivos: num(t('k-inactivos')), tabla: num((document.querySelector('#tabla [data-n]') || {}).textContent),
              conteo: document.querySelector('.conteo-filtro').textContent };
            out.tabs = Object.fromEntries([...document.querySelectorAll('[data-n-tab]')].map(e => [e.dataset.nTab, num(e.textContent)]));
            out.tablas = Object.fromEntries(['nuevos', 'modificados', 'inactivos'].map(x => { const e = document.querySelector('#tabla-' + x + ' [data-n]'); return [x, e ? num(e.textContent) : null]; }));
            const ev = g('g-evolucion'); if (ev) out.evolucion = ultimo(ev[0]);
            const act = g('g-activos'); if (act) out.g_activos = ultimo(act[0]);
            const nov = g('g-novedades'); if (nov) out.g_novedades = Object.fromEntries(nov.map(tr => [tr.name.split(' · ')[0], ultimo(tr)]));
            const div = g('g-division'); if (div && div[0].y) out.suma_division = div.reduce((a, tr) => a + ultimo(tr), 0);
            const sec = g('g-sector'); if (sec) out.suma_sector = sec[0].values.reduce((a, b) => a + b, 0);
            const per = g('g-periodos'); if (per) out.suma_periodos = per[0].y.reduce((a, b) => a + b, 0);
            // Modificados: registros por tipo de cambio, aumentos/reducciones y transiciones de modalidad
            const tip = g('g-tipos'); if (tip) out.tipos = Object.fromEntries(tip.map(tr => [tr.name.split(' \u00b7 ')[0], ultimo(tr)]));
            const cre = g('g-creditos'); if (cre) out.creditos = [cre[0].y.reduce((a, b) => a + b, 0), cre[1].customdata.reduce((a, b) => a + b, 0)];
            const pdi = g('g-periodos-dir'); if (pdi) out.periodos = [pdi[0].y.reduce((a, b) => a + b, 0), pdi[1].customdata.reduce((a, b) => a + b, 0)];
            const caum = g('g-costo-aumentos'); if (caum) out.costo_aumentos = Array.from(caum[0].y);
            const cred = g('g-costo-reducciones'); if (cred) out.costo_reducciones = Array.from(cred[0].y);
            const tra = g('g-transiciones'); if (tra) out.transiciones = tra[0].z.reduce((a, f) => a + f.reduce((x, y) => x + y, 0), 0);
            out.vacias = [...document.querySelectorAll('.grafica')].filter(e => !e.data).map(e => e.id);
            return out;""")


# ── Pruebas ───────────────────────────────────────────────────────────────────

def rango(desde, hasta):
    """Fechas de ejecución entre `desde` y `hasta` (inclusive)."""
    return [f for f in C["fechas_ejecucion"] if desde <= f <= hasta]


def subtitulo_activos(fa, filtro, busqueda):
    """
    Texto esperado bajo el KPI de programas activos, calculado desde el histórico sin usar el código del Dashboard:
    variación frente a la ejecución inmediatamente anterior (aunque quede fuera del periodo filtrado) con el mismo
    formato del correo, o la fecha del corte si no existe una ejecución anterior.
    """
    if not fa:
        return "Sin ejecuciones en el periodo"
    todas = C["fechas_activos"]
    i = todas.index(fa[-1])
    fmt = lambda iso: f"{iso[8:10]}/{iso[5:7]}/{iso[:4]}"  # noqa: E731
    if i == 0:
        return f"Programas activos al {fmt(fa[-1])}"
    hoy = len(filtrar(historico(todas[i]), filtro, busqueda, CAMPOS_BUSQUEDA))
    antes = len(filtrar(historico(todas[i - 1]), filtro, busqueda, CAMPOS_BUSQUEDA))
    d = hoy - antes
    cifra = "Sin variación" if d == 0 else f"{'+' if d > 0 else '−'}{abs(d):,}".replace(",", ".")
    return f"{cifra} frente al {fmt(todas[i - 1])}"


def esperado_inicio(filtro, busqueda=None, fechas=None):
    """Valores esperados en Inicio; `fechas` = ejecuciones seleccionadas (None: todas)."""
    permitida = (lambda f: True) if fechas is None else set(fechas).__contains__
    fa = [f for f in C["fechas_activos"] if permitida(f)]
    fe = [f for f in C["fechas_ejecucion"] if permitida(f)]
    activos = len(filtrar(historico(fa[-1]), filtro, busqueda, CAMPOS_BUSQUEDA)) if fa else 0
    out = {"activos": activos, "subtitulo_activos": subtitulo_activos(fa, filtro, busqueda)}
    for t in NOV:
        df = NOV[t]
        if fechas is not None:
            df = df[df.FECHA_DE_OBTENCION.isin(list(fechas))]
        df = filtrar(df, filtro, busqueda, CAMPOS_BUSQUEDA)
        out[f"{t}_periodo"] = len(df)
        out[t] = int((df.FECHA_DE_OBTENCION == (fe[-1] if fe else "")).sum())
    return out


def filas_detalle(tipo, filtro, busqueda=None, fechas=None):
    """Registros de una página de detalle que cumplen los filtros, calculados en Python desde Novedades/."""
    df = NOV[tipo]
    if fechas is not None:
        df = df[df.FECHA_DE_OBTENCION.isin(list(fechas))]
    return filtrar(df, filtro, busqueda, CAMPOS_BUSQUEDA)


def esperado_detalle(tipo, filtro, busqueda=None, fechas=None):
    """Número de registros esperados en una página de detalle."""
    return len(filas_detalle(tipo, filtro, busqueda, fechas))


def esperado_cambios(df):
    """
    Lo que deben mostrar las gráficas de cambios de Modificados para los registros `df`, sin importar el filtro de tipo de cambio:
    registros por tipo, aumentos y reducciones de créditos y de periodos, y transiciones de modalidad.
    """
    out = {"tipos": {}, "creditos": [0, 0], "periodos": [0, 0], "transiciones": 0,
           "costo_aumentos": [0] * len(RANGOS_COSTO_AUMENTO), "costo_reducciones": [0] * len(RANGOS_COSTO_REDUCCION)}
    grupos = set(C["catalogos"]["grupos_modalidad"])
    for cb in df["_CB"]:
        for tipo in cb:
            out["tipos"][tipo] = out["tipos"].get(tipo, 0) + 1
        for clave, tipo in (("creditos", "NUMERO DE CREDITOS"), ("periodos", "NUMERO DE PERIODOS")):
            n = par_numerico(cb.get(tipo))
            if n and n[1] != n[0]:
                out[clave][0 if n[1] > n[0] else 1] += 1
        n = par_numerico(cb.get("COSTO DE MATRICULA"))
        destino = rango_costo(*n) if n else None
        if destino:
            out["costo_aumentos" if destino[0] == "aumentos" else "costo_reducciones"][destino[1]] += 1
        if "MODALIDAD" in cb and all(catalogos.modalidad_grupo(x) in grupos for x in cb["MODALIDAD"][:2]):
            out["transiciones"] += 1
    return out


def comparar_inicio(p, nombre, filtro, busqueda=None, fechas=None):
    """Compara KPIs, pestañas, tablas y gráficas de Inicio con el cálculo independiente en Python."""
    e, s = esperado_inicio(filtro, busqueda, fechas), p.estado()
    ok = verificar(f"inicio · {nombre} · KPI activos", s["activos"] == e["activos"], f"{s['activos']} vs {e['activos']}")
    ok &= verificar(f"inicio · {nombre} · variación del KPI activos", s["activos_sub"] == e["subtitulo_activos"],
                    f"{s['activos_sub']!r} vs {e['subtitulo_activos']!r}")
    for t in NOV:
        ok &= verificar(f"inicio · {nombre} · KPI {t}", s[t] == e[t], f"{s[t]} vs {e[t]}")
        ok &= verificar(f"inicio · {nombre} · tabla de {t} (pestaña y registros)",
                        s["tabs"][t] == e[f"{t}_periodo"] == s["tablas"][t], f"pestaña {s['tabs'][t]} · tabla {s['tablas'][t]} vs {e[f'{t}_periodo']}")
    if s.get("g_novedades"):
        ok &= verificar(f"inicio · {nombre} · gráfica novedades acumuladas",
                        [s["g_novedades"].get(k) for k in ("NUEVOS", "MODIFICADOS", "INACTIVOS")]
                        == [e["nuevos_periodo"], e["modificados_periodo"], e["inactivos_periodo"]],
                        f"{s['g_novedades']} vs {[e['nuevos_periodo'], e['modificados_periodo'], e['inactivos_periodo']]}")
    if e["activos"]:
        ok &= verificar(f"inicio · {nombre} · coherencia activos (línea, torta, división)",
                        s.get("g_activos") == s.get("suma_sector") == s.get("suma_division") == e["activos"],
                        f"línea {s.get('g_activos')} · torta {s.get('suma_sector')} · división {s.get('suma_division')}")
    return ok


def comparar_detalle(p, tipo, nombre, filtro, busqueda=None, fechas=None):
    """Compara total, tabla y gráficas de una página de detalle con el cálculo independiente en Python."""
    e, s = esperado_detalle(tipo, filtro, busqueda, fechas), p.estado()
    ok = verificar(f"{tipo} · {nombre} · TOTAL", s["total"] == e, f"{s['total']} vs {e}")
    ok &= verificar(f"{tipo} · {nombre} · tabla", s["tabla"] == e, f"{s['tabla']} vs {e}")
    if e:
        ok &= verificar(f"{tipo} · {nombre} · coherencia (evolución, división, torta)",
                        s.get("evolucion") == s.get("suma_division") == s.get("suma_sector") == e,
                        f"evolución {s.get('evolucion')} · división {s.get('suma_division')} · torta {s.get('suma_sector')}")
    if tipo == "modificados":
        # Las gráficas de tipos de cambio, créditos, periodos y modalidad usan todos los cambios de cada registro filtrado
        c, x = esperado_cambios(filas_detalle(tipo, filtro, busqueda, fechas)), s
        ok &= verificar(f"{tipo} · {nombre} · registros por tipo de cambio (un registro cuenta en cada uno de sus tipos)", (x.get("tipos") or {}) == c["tipos"], f"{x.get('tipos')} vs {c['tipos']}")
        ok &= verificar(f"{tipo} · {nombre} · aumentos y reducciones de créditos", (x.get("creditos") or [0, 0]) == c["creditos"], f"{x.get('creditos')} vs {c['creditos']}")
        ok &= verificar(f"{tipo} · {nombre} · aumentos y reducciones de periodos", (x.get("periodos") or [0, 0]) == c["periodos"], f"{x.get('periodos')} vs {c['periodos']}")
        ok &= verificar(f"{tipo} · {nombre} · histograma de aumentos de costo de matrícula (registros por rango)",
                        (x.get("costo_aumentos") or [0] * len(c["costo_aumentos"])) == c["costo_aumentos"], f"{x.get('costo_aumentos')} vs {c['costo_aumentos']}")
        ok &= verificar(f"{tipo} · {nombre} · histograma de reducciones de costo de matrícula (registros por rango)",
                        (x.get("costo_reducciones") or [0] * len(c["costo_reducciones"])) == c["costo_reducciones"], f"{x.get('costo_reducciones')} vs {c['costo_reducciones']}")
        ok &= verificar(f"{tipo} · {nombre} · transiciones de modalidad", (x.get("transiciones") or 0) == c["transiciones"], f"{x.get('transiciones')} vs {c['transiciones']}")
    return ok


def clic_dia(p, iso):
    """Clic real sobre el día `iso` del calendario abierto (muestra primero su mes)."""
    dia = p.js("""const fp = document.querySelector('.fs-cuerpo > div')._flatpickr; fp.jumpToDate(arguments[0]);
        return [...fp.daysContainer.querySelectorAll('.flatpickr-day')].find(d => !d.classList.contains('prevMonthDay')
            && !d.classList.contains('nextMonthDay') && fp.formatDate(d.dateObj, 'Y-m-d') === arguments[0]) || null;""", iso)
    assert dia is not None, f"el calendario no muestra el día {iso}"
    p.js("arguments[0].scrollIntoView({block: 'center'});", dia)
    dia.click()
    p.esperar_listo()


def abrir_fechas(p, modo):
    """Abre el selector de fechas en el modo indicado (fecha, rango, mes o anio)."""
    p.cerrar()
    p.d.find_element(By.CSS_SELECTOR, ".fs-btn").click()
    p.d.find_element(By.CSS_SELECTOR, f'[data-modo="{modo}"]').click()


def clic_valor_fecha(p, selector):
    """Clic real sobre un mes o año del selector de fechas."""
    el = p.d.find_element(By.CSS_SELECTOR, selector)
    p.js("arguments[0].scrollIntoView({block: 'center'});", el)
    el.click()
    p.esperar_listo()


def etiqueta_fechas(p):
    """Texto del botón del selector de fechas."""
    return p.js("return document.querySelector('.fs-btn span').textContent")


def probar_fechas(p, comparar):
    """Fecha puntual, rango, mes y año con selección múltiple no contigua (clics reales sobre el selector)."""
    fe = sorted(disponibles_esperados(p.frames, {}, None, "fechas") & set(C["fechas_ejecucion"]))   # solo se habilitan las fechas con datos
    # FECHA: varias ejecuciones sin incluir las intermedias
    a, b, c = fe[-1], fe[-3], fe[-2]
    abrir_fechas(p, "fecha")
    clic_dia(p, a); clic_dia(p, b)
    comparar("fechas puntuales múltiples", {}, fechas=[a, b])
    verificar(f"{p.nombre} · fechas · etiqueta con varias fechas y sin la intermedia", etiqueta_fechas(p) == "2 FECHAS" and c not in [a, b], etiqueta_fechas(p))
    clic_dia(p, a)
    comparar("fecha puntual tras quitar una", {}, fechas=[b])
    verificar(f"{p.nombre} · fechas · quitar una fecha deja la otra", etiqueta_fechas(p) == f"{b[8:10]}/{b[5:7]}/{b[:4]}", etiqueta_fechas(p))
    clic_dia(p, b)
    comparar("fechas puntuales sin selección", {})
    verificar(f"{p.nombre} · fechas · sin fechas marcadas vuelve a TODAS LAS FECHAS", etiqueta_fechas(p) == "TODAS LAS FECHAS", etiqueta_fechas(p))
    # RANGO: dos clics sobre ejecuciones con días sin ejecución entre ambas (regresión del rango que no se completaba)
    ini, fin = fe[-6], fe[-2]
    abrir_fechas(p, "rango")
    clic_dia(p, ini); clic_dia(p, fin)
    verificar(f"{p.nombre} · rango · se completa con dos clics", " A " in etiqueta_fechas(p), etiqueta_fechas(p))
    comparar("rango entre dos ejecuciones", {}, fechas=rango(ini, fin))
    # RANGO con extremos que no son ejecuciones: incluye las ejecuciones intermedias
    p.d.find_element(By.CSS_SELECTOR, ".fs-quitar").click(); p.esperar_listo()
    dia_sin = next(f for f in (pd.Timestamp(fe[-6]) + pd.Timedelta(days=k) for k in range(1, 6)) if f.strftime("%Y-%m-%d") not in C["fechas_ejecucion"]).strftime("%Y-%m-%d")
    abrir_fechas(p, "rango")
    clic_dia(p, dia_sin); clic_dia(p, fe[-1])
    comparar("rango con inicio sin ejecución", {}, fechas=rango(dia_sin, fe[-1]))
    p.d.find_element(By.CSS_SELECTOR, ".fs-quitar").click(); p.esperar_listo()
    # MES: dos meses sin el intermedio
    meses = sorted({f[:7] for f in fe})
    m1, m2 = meses[-5], meses[-3]
    abrir_fechas(p, "mes")
    clic_valor_fecha(p, f'[data-mes="{m1}"]'); clic_valor_fecha(p, f'[data-mes="{m2}"]')
    comparar("meses múltiples", {}, fechas=[f for f in fe if f[:7] in (m1, m2)])
    verificar(f"{p.nombre} · meses · etiqueta con varios meses", etiqueta_fechas(p) == "2 MESES", etiqueta_fechas(p))
    clic_valor_fecha(p, f'[data-mes="{m1}"]')
    comparar("mes tras quitar uno", {}, fechas=[f for f in fe if f[:7] == m2])
    p.d.find_element(By.CSS_SELECTOR, ".fs-quitar").click(); p.esperar_listo()
    # AÑO: dos años sin el intermedio
    anios = sorted({f[:4] for f in fe})
    abrir_fechas(p, "anio")
    clic_valor_fecha(p, f'[data-anio="{anios[0]}"]'); clic_valor_fecha(p, f'[data-anio="{anios[-1]}"]')
    comparar("años múltiples", {}, fechas=[f for f in fe if f[:4] in (anios[0], anios[-1])])
    verificar(f"{p.nombre} · años · etiqueta con varios años", etiqueta_fechas(p) == "2 AÑOS", etiqueta_fechas(p))
    # Un tipo de selección reemplaza al anterior
    abrir_fechas(p, "mes")
    clic_valor_fecha(p, f'[data-mes="{m2}"]')
    comparar("mes tras año (reemplaza la selección)", {}, fechas=[f for f in fe if f[:7] == m2])
    # Restablecer con la × y con el botón del panel
    p.d.find_element(By.CSS_SELECTOR, ".fs-quitar").click(); p.esperar_listo()
    verificar(f"{p.nombre} · restablecer fechas con ×", etiqueta_fechas(p) == "TODAS LAS FECHAS")
    comparar("tras restablecer fechas", {})
    abrir_fechas(p, "anio")
    clic_valor_fecha(p, f'[data-anio="{anios[0]}"]')
    p.d.find_element(By.CSS_SELECTOR, ".btn-reset").click(); p.esperar_listo()
    verificar(f"{p.nombre} · restablecer fechas con TODAS LAS FECHAS", etiqueta_fechas(p) == "TODAS LAS FECHAS")
    # Una fecha sin ejecución no debe poder seleccionarse
    abrir_fechas(p, "fecha")
    n = p.js(f"const f = document.querySelector('.fs-cuerpo > div')._flatpickr; f.setDate('{dia_sin}', false); return f.selectedDates.length;")
    verificar(f"{p.nombre} · fecha sin ejecución rechazada", n == 0, str(n))
    p.cerrar()


def probar_tabla(p, filas_ref):
    """Orden por cada columna según su tipo de dato y paginación de la tabla."""
    cols = p.js("return [...document.querySelectorAll('#tabla th')].map(t => t.dataset.c)")
    for c in cols:
        serie = filas_ref[c] if c in filas_ref else pd.Series(dtype=object)
        vals = serie.dropna()
        vals = vals[vals.astype(str) != ""]
        if vals.empty:
            continue
        es_fecha = c.startswith("FECHA_") or c in ("VIGENCIA_TRANSITORIA", "REACTIVADO_POSTERIORMENTE")
        p.js("document.querySelector(`#tabla th[data-c='${arguments[0]}']`).click()", c); time.sleep(0.25)
        primero_1 = p.js("const j=[...document.querySelectorAll('#tabla th')].map(t=>t.dataset.c).indexOf(arguments[0]); return document.querySelector('#tabla tbody tr').children[j].textContent", c)
        p.js("document.querySelector(`#tabla th[data-c='${arguments[0]}']`).click()", c); time.sleep(0.25)
        primero_2 = p.js("const j=[...document.querySelectorAll('#tabla th')].map(t=>t.dataset.c).indexOf(arguments[0]); return document.querySelector('#tabla tbody tr').children[j].textContent", c)
        if es_fecha:
            fechas = pd.to_datetime(vals.astype(str).str[:10], errors="coerce").dropna()
            fmt = lambda x: x.strftime("%d/%m/%Y")  # noqa: E731
            esperado = {fmt(fechas.max()), fmt(fechas.min())}
        else:
            texto = vals.astype(str).str.strip()
            if texto.str.fullmatch(r"\d{16,}").all():
                enteros = texto.map(int)  # códigos largos: comparación exacta (sin pérdida de precisión)
                esperado = {str(enteros.max()), str(enteros.min())}
            else:
                num = pd.to_numeric(texto.str.replace(",", "."), errors="coerce")
                largos = texto.str.replace(r"\D", "", regex=True).str.len() > 15
                if not (num.notna().all() and not texto.str.match(r"^0\d").any() and not largos.any()):
                    continue  # texto: el orden alfabético se valida aparte

                def f(x, c=c):
                    if c.startswith("COSTO_"):
                        return f"{round(x):,}".replace(",", ".")
                    if float(x).is_integer():
                        return str(int(x))
                    return f"{float(x):.4f}".rstrip("0").rstrip(".").replace(".", ",")
                esperado = {f(num.max()), f(num.min())}
        verificar(f"{p.nombre} · orden {c}", {primero_1, primero_2} == esperado, f"{primero_1}/{primero_2} vs {sorted(esperado)}")
    # Paginación
    p.js("document.querySelector('[data-p=\"1\"]').click()"); time.sleep(0.2)
    pag = p.js("return document.querySelector('[data-pag]').textContent")
    p.js("document.querySelector('[data-p=\"-1\"]').click()"); time.sleep(0.2)
    pag2 = p.js("return document.querySelector('[data-pag]').textContent")
    verificar(f"{p.nombre} · paginación", pag.startswith("PÁGINA 2") and pag2.startswith("PÁGINA 1"), f"{pag} / {pag2}")


MIME_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def exportar_xlsx(p, selector):
    """Pulsa el botón DESCARGAR `selector` (se intercepta el archivo que genera el navegador) y retorna lo descargado y lo que muestra la tabla."""
    return p.d.execute_async_script("""const listo = arguments[arguments.length - 1], selector = arguments[0];
      (async () => {
        let blob = null, nombre = null; const o1 = URL.createObjectURL, o2 = HTMLAnchorElement.prototype.click;
        // Solo se intercepta el archivo de Excel: la librería de compresión también usa URL.createObjectURL para su proceso en segundo plano
        URL.createObjectURL = (b) => { if (b.type.includes('spreadsheetml')) { blob = b; return 'blob:x'; } return o1.call(URL, b); };
        HTMLAnchorElement.prototype.click = function () { nombre = this.download; };
        const boton = document.querySelector(selector); boton.click();
        for (let i = 0; i < 300 && !blob; i++) await new Promise(r => setTimeout(r, 100));
        URL.createObjectURL = o1; HTMLAnchorElement.prototype.click = o2;
        const tabla = boton.closest('.tabla-cab').parentElement;
        const bytes = new Uint8Array(await blob.arrayBuffer()); let s = '';
        for (let i = 0; i < bytes.length; i += 32768) s += String.fromCharCode.apply(null, bytes.subarray(i, i + 32768));
        listo({ nombre, tipo: blob.type, b64: btoa(s), tabla: Number(tabla.querySelector('[data-n]').textContent.replace(/\\D/g, '')),
                encabezados: [...tabla.querySelectorAll('th')].map(th => th.dataset.c.replace(/_/g, ' ')), boton: boton.textContent.trim() });
      })().catch(e => listo({ error: String(e) }));""", selector)


def verificar_xlsx(nombre, r, df):
    """
    El .xlsx descargado se genera en el navegador con solo los registros filtrados `df`: mismas columnas y filas que la tabla,
    fechas como fecha (sin hora), números como números y textos sin pérdida de tildes ni de la Ñ, y sin fórmulas.
    """
    if r.get("error") or not r.get("b64"):
        verificar(f"{nombre} · exportación Excel", False, json.dumps(r)[:200])
        return
    datos = base64.b64decode(r["b64"])
    verificar(f"{nombre} · exportación Excel · archivo .xlsx con el nombre de la ejecución y el botón vuelve a DESCARGAR",
              datos[:2] == b"PK" and r["tipo"] == MIME_XLSX and r["nombre"].endswith(".xlsx") and C["ultima_ejecucion"] in r["nombre"] and r["boton"] == "DESCARGAR",
              f"{r['nombre']} · {r['tipo']} · {r['boton']}")
    hoja = openpyxl.load_workbook(io.BytesIO(datos)).active
    filas = list(hoja.iter_rows(values_only=True))
    enc, cuerpo = [str(x) for x in filas[0]], filas[1:]
    verificar(f"{nombre} · exportación Excel · solo los registros filtrados ({len(df)})", len(cuerpo) == r["tabla"] == len(df), f"{len(cuerpo)} filas · tabla {r['tabla']} · esperado {len(df)}")
    verificar(f"{nombre} · exportación Excel · mismas columnas que la tabla, en el mismo orden", enc == r["encabezados"], f"{enc[:5]} vs {r['encabezados'][:5]}")
    col = lambda c: enc.index(c.replace("_", " "))  # noqa: E731
    j_cod, j_fecha, j_nombre = col("CODIGO_SNIES_DEL_PROGRAMA"), col("FECHA_DE_OBTENCION"), col("NOMBRE_DEL_PROGRAMA")
    esperado = sorted((codigo_texto(c), f, str(n)) for c, f, n in zip(df["CODIGO_SNIES_DEL_PROGRAMA"], df["FECHA_DE_OBTENCION"].astype(str), df["NOMBRE_DEL_PROGRAMA"].fillna("")))
    obtenido = sorted((codigo_texto(f[j_cod]), f[j_fecha].strftime("%Y-%m-%d") if isinstance(f[j_fecha], datetime.datetime) else str(f[j_fecha]), str(f[j_nombre] if f[j_nombre] is not None else "")) for f in cuerpo)
    verificar(f"{nombre} · exportación Excel · código, fecha y nombre de cada registro sin pérdida (tildes y Ñ)", obtenido == esperado, f"{obtenido[:1]} vs {esperado[:1]}")
    verificar(f"{nombre} · exportación Excel · FECHA_DE_OBTENCION como fecha de Excel (dd/mm/yyyy, sin hora)",
              bool(cuerpo) and all(isinstance(f[j_fecha], datetime.datetime) and f[j_fecha].hour == f[j_fecha].minute == 0 for f in cuerpo)
              and hoja.cell(row=2, column=j_fecha + 1).number_format == "dd/mm/yyyy", f"{cuerpo[0][j_fecha]!r}" if cuerpo else "")
    if "CAMBIO DETECTADO" in enc:
        j = enc.index("CAMBIO DETECTADO")
        verificar(f"{nombre} · exportación Excel · CAMBIO_DETECTADO completo (todos los cambios del programa)",
                  sorted(str(f[j]) for f in cuerpo) == sorted(df["CAMBIO_DETECTADO"].astype(str)), "")
    for c in ("NUMERO_CREDITOS", "COSTO_MATRICULA_ESTUD_NUEVOS"):
        if c.replace("_", " ") in enc:
            j = col(c)
            verificar(f"{nombre} · exportación Excel · {c} como número", all(f[j] is None or isinstance(f[j], (int, float)) for f in cuerpo), "")
    verificar(f"{nombre} · exportación Excel · sin fórmulas", not any(celda.data_type == "f" for fila in hoja.iter_rows() for celda in fila), "")


def probar_exportacion(p, tipo):
    """DESCARGAR genera en el navegador un .xlsx solo con los registros filtrados; sin filtros, con todos los de la página."""
    aislar(p, p.claves.index("sectores"), "PRIVADO")
    p.cerrar()
    verificar_xlsx(f"{p.nombre} · filtrado por sector", exportar_xlsx(p, "#tabla [data-descargar]"), filas_detalle(tipo, {"sectores": "PRIVADO"}))
    reset_filtros(p)
    verificar_xlsx(f"{p.nombre} · sin filtros", exportar_xlsx(p, "#tabla [data-descargar]"), NOV[tipo])


def probar_orden_leyendas(p):
    """Gráficas de líneas con varias series: leyenda de mayor a menor TOTAL (valor final de cada serie)."""
    info = p.js("""return [...document.querySelectorAll('.grafica')].filter(e => e.data && e.data.length > 1
                    && e.data.every(t => t.type === 'scatter' && t.mode === 'lines'))
                  .map(e => ({ id: e.id, totales: e.data.map(t => t.y[t.y.length - 1]) }));""")
    mal = [f'{i["id"]}:{i["totales"]}' for i in info if any(a < b for a, b in zip(i["totales"], i["totales"][1:]))]
    verificar(f"{p.nombre} · leyendas de mayor a menor ({len(info)} gráficas de líneas)", info and not mal, str(mal[:3]))


def probar_sin_punteadas(p):
    """Todas las líneas de las gráficas son continuas."""
    estilos = p.js("""return [...document.querySelectorAll('.grafica')].flatMap(e => (e.data || []).filter(t => t.type === 'scatter')
        .map(t => ({ id: e.id, dash: (t.line || {}).dash })));""")
    mal = [e for e in estilos if e["dash"] not in (None, "solid")]
    verificar(f"{p.nombre} · gráficas de líneas sin líneas punteadas ({len(estilos)} series)", bool(estilos) and not mal, str(mal[:3]))


def nombres_cine(p):
    """Nombres de las series de la gráfica de evolución por campo de CINE específico."""
    return p.js("return (document.getElementById('g-cine').data || []).map(t => t.name.split(' · ')[0])")


def volumen_cine(df):
    """Campos de CINE específico por volumen de registros (de mayor a menor, empates por nombre)."""
    conteo = df["CINE_F_2013_AC_CAMPO_ESPECIFIC"].value_counts()
    return sorted(conteo.index, key=lambda c: (-conteo[c], c)), conteo


def es_top(nombres, df, n):
    """¿`nombres` son n campos de los de mayor volumen? (los empates en el límite pueden resolverse de cualquier forma)."""
    orden, conteo = volumen_cine(df)
    corte = conteo[orden[min(n, len(orden)) - 1]]
    seguros = {c for c in orden if conteo[c] > corte}
    return len(nombres) == min(n, len(orden)) and seguros <= set(nombres) and all(conteo[c] >= corte for c in nombres)


def marcados(p, selector):
    """Campos de CINE marcados en un desplegable (el del filtro superior o el de la gráfica)."""
    return set(p.js("""const ms = document.querySelector(arguments[0]);
        return [...ms.querySelectorAll('.ms-ops [data-op]')].filter(c => c.checked).map(c => c.dataset.op);""", selector))


def texto_boton(p, selector):
    """Texto del botón de un desplegable."""
    return p.js("return document.querySelector(arguments[0] + ' > .ms-btn').textContent.trim()", selector)


def clic_cine_grafica(p, selector):
    """Clic real sobre un control del desplegable de CINE de la gráfica (lo abre si hace falta)."""
    ms = p.d.find_element(By.CSS_SELECTOR, "#cine-ctrl .ms")
    if "abierto" not in ms.get_attribute("class"):
        p.cerrar()
        ms.find_element(By.CSS_SELECTOR, ".ms-btn").click()
    el = ms.find_element(By.CSS_SELECTOR, selector)
    p.js("arguments[0].scrollIntoView({block: 'center'});", el)
    el.click()
    p.esperar_listo()


def expandir_cine_grafica(p, gid):
    """Expande un campo amplio del desplegable de la gráfica."""
    ms = p.d.find_element(By.CSS_SELECTOR, "#cine-ctrl .ms")
    if "abierto" not in ms.get_attribute("class"):
        p.cerrar()
        ms.find_element(By.CSS_SELECTOR, ".ms-btn").click()
    grupo = ms.find_element(By.CSS_SELECTOR, f'[data-g="{gid}"]').find_element(By.XPATH, "./ancestor::div[contains(@class,'ms-grupo')]")
    if p.js("const h = arguments[0].querySelector('.ms-hijos'); return !!h && h.hidden", grupo):
        grupo.find_element(By.CSS_SELECTOR, ".ms-expandir").click()
    return grupo


def total_pagina(p, tipo, filtro):
    """(esperado, mostrado) de la métrica principal de la página para un filtro."""
    if tipo is None:
        return esperado_inicio(filtro)["activos"], p.estado()["activos"]
    return esperado_detalle(tipo, filtro), p.estado()["total"]


def opciones_filtro(p, indice, visibles=True):
    """Valores (data-op) de las opciones de un filtro en el orden mostrado; por defecto solo las visibles (disponibles)."""
    return p.js("""const ms = document.querySelectorAll('.filtros .ms')[arguments[0]], solo = arguments[1], unin = arguments[2];
        const ops = [...ms.querySelectorAll('.ms-ops [data-op]')].filter(i => !solo || !i.closest('.ms-op').hidden).map(i => i.dataset.op);
        // Uninorte es un grupo sin hijos expandibles: su casilla es el grupo y su valor, el código de la institución
        const g = ms.querySelector(".ms-grupo[data-grupo='uninorte']");
        if (g && (!solo || !g.hidden)) ops.unshift(String(unin));
        return ops;""", indice, visibles, C["catalogos"]["uninorte"])


def marcadas(p, indice):
    """Valores de las opciones marcadas (casillas de opción) de un filtro."""
    return p.js("""const ms = document.querySelectorAll('.filtros .ms')[arguments[0]];
        return [...ms.querySelectorAll('.ms-ops [data-op]')].filter(i => i.checked).map(i => i.dataset.op);""", indice)


def texto_conteo(p):
    """Texto del conteo de registros de la barra de filtros."""
    return p.js("return document.querySelector('.conteo-filtro').textContent")


def clic_opcion(p, indice, selector):
    """Abre el filtro `indice` y hace clic real sobre el control que cumple `selector`."""
    p.abrir(indice)
    clic_en(p, indice, selector)


def clic_en(p, indice, selector):
    """Clic real sobre el control `selector` del filtro `indice`, sin cerrar el panel si ya está abierto (lo abre si no lo está)."""
    ms = p.d.find_elements(By.CSS_SELECTOR, ".filtros .ms")[indice]
    if "abierto" not in ms.get_attribute("class"):
        p.abrir(indice)
    el = p.d.find_elements(By.CSS_SELECTOR, ".filtros .ms")[indice].find_element(By.CSS_SELECTOR, selector)
    p.js("arguments[0].scrollIntoView({block: 'center'});", el)
    try:
        el.click()
    except Exception:   # un control dentro de un grupo contraído no admite el clic del navegador: se hace sobre el elemento
        p.js("arguments[0].click();", el)
    p.esperar_listo()


def clic_op(p, indice, valor):
    """Clic sobre la casilla de la opción `valor` del filtro `indice` (la marca o la desmarca)."""
    p.abrir(indice)
    existe = p.js("""const ms = document.querySelectorAll('.filtros .ms')[arguments[0]];
        return [...ms.querySelectorAll('[data-op]')].some(e => e.dataset.op === arguments[1]);""", indice, valor)
    assert existe, f"{p.nombre}: sin opción {valor!r} en el filtro {indice}"
    clic_en(p, indice, f'[data-op="{valor}"]')


def aislar_selector(p, indice, selector):
    """
    Deja marcado solo el control `selector` como lo haría una persona: abre el filtro, desmarca TODOS (queda sin ninguna opción
    marcada) y marca la opción, que tiene prioridad. El panel queda abierto.
    """
    p.abrir(indice)
    if todos_marcado(p, indice):
        clic_en(p, indice, "[data-todos]")
    clic_en(p, indice, selector)


def aislar(p, indice, valor, que="op"):
    """Deja marcada solo la opción `valor` ('op') o el grupo `valor` ('g') del filtro `indice` (desmarca TODOS y marca la opción)."""
    aislar_selector(p, indice, f'[data-op="{valor}"]' if que == "op" else f'[data-g="{valor}"]')


def todos_marcado(p, indice):
    """¿Está marcada la opción TODOS/TODAS del filtro `indice`?"""
    return p.js("return document.querySelectorAll('.filtros .ms')[arguments[0]].querySelector('[data-todos]').checked", indice)


def reset_filtros(p):
    """Restablece todos los filtros con el botón LIMPIAR FILTROS."""
    p.cerrar()
    boton = p.d.find_element(By.CSS_SELECTOR, ".filtros .btn-limpiar")
    p.js("arguments[0].scrollIntoView({block: 'center'});", boton)
    boton.click()
    p.esperar_listo()


def probar_filtro_plano(p, comparar, indice, clave, muestra):
    """
    Lista plana encadenada: orden alfabético con TODOS primero; sin botón AISLAR ni aviso de última opción; marcar una opción tras
    desmarcar TODOS (tiene prioridad); selección vacía = TODOS, que se restablece al cerrar; exclusión de una opción.
    """
    valores = opciones_filtro(p, indice)
    info = p.js("""const ms = document.querySelectorAll('.filtros .ms')[arguments[0]];
        const et = [...ms.querySelectorAll('.ms-ops .ms-op:not([hidden]) .ms-txt')].map(l => l.textContent.trim());
        const primero = ms.querySelector('.ms-panel > .ms-op, .ms-panel > input + .ms-op');
        return { alfabetico: et.every((v, i) => i === 0 || et[i - 1].localeCompare(v, 'es') <= 0), todosPrimero: !!primero && primero.classList.contains('todos'),
                 todasMarcadas: [...ms.querySelectorAll('.ms-ops [data-op]')].every(i => i.checked),
                 sinAislar: !ms.querySelector('.ms-aislar, [data-aislar], [data-aislar-g], .ms-aviso') };""", indice)
    verificar(f"{p.nombre} · filtro {clave} en orden alfabético con TODOS primero", info["alfabetico"] and info["todosPrimero"], str(info))
    verificar(f"{p.nombre} · filtro {clave} inicia con TODOS y todas las opciones marcadas", todos_marcado(p, indice) and info["todasMarcadas"], str(info))
    verificar(f"{p.nombre} · filtro {clave} sin botón AISLAR ni aviso de última opción", info["sinAislar"], str(info))
    elegidos = list(dict.fromkeys(valores if len(valores) <= 6 else valores[:2] + valores[-1:]))
    todas = len(opciones_filtro(p, indice, False))
    for v in elegidos:
        aislar(p, indice, v)
        comparar(f"{clave}={v}", {clave: v})
        verificar(f"{p.nombre} · {clave}={v} · desmarcar TODOS y marcar una opción deja solo esa marcada", marcadas(p, indice) == [v] and not todos_marcado(p, indice), str(marcadas(p, indice)[:3]))
        # La última opción marcada se puede desmarcar: sin ninguna opción el filtro actúa como TODOS
        clic_en(p, indice, f'[data-op="{v}"]')
        verificar(f"{p.nombre} · {clave}={v} · desmarcar la última opción deja la selección vacía, sin aviso", marcadas(p, indice) == [] and not todos_marcado(p, indice), str(marcadas(p, indice)[:3]))
        comparar(f"{clave} sin ninguna opción marcada (actúa como TODOS)", {})
        p.cerrar()
        verificar(f"{p.nombre} · {clave} · al cerrar sin ninguna opción marcada vuelve TODOS con todas las opciones marcadas",
                  todos_marcado(p, indice) and len(marcadas(p, indice)) == todas, f"{len(marcadas(p, indice))} de {todas}")
        comparar(f"{clave} tras cerrar sin selección", {})
        aislar(p, indice, v)
        clic_en(p, indice, "[data-todos]")                          # marcar TODOS: todas las opciones
        verificar(f"{p.nombre} · {clave} · marcar TODOS selecciona todas", todos_marcado(p, indice) and len(marcadas(p, indice)) == todas, "")
        comparar(f"{clave} tras marcar TODOS", {})
    # Excluir una opción partiendo de TODOS
    v = valores[0]
    clic_op(p, indice, v)
    verificar(f"{p.nombre} · {clave} · desmarcar una opción desactiva TODOS", not todos_marcado(p, indice))
    comparar(f"{clave} excepto {v}", {clave: ("excepto", v)})
    clic_op(p, indice, v)
    verificar(f"{p.nombre} · {clave} · marcar de nuevo la opción activa TODOS", todos_marcado(p, indice))
    comparar(f"{clave} tras volver a marcar", {})
    # TODOS se puede desmarcar: sin opciones marcadas el filtro actúa como TODOS y elegir una opción tiene prioridad
    clic_en(p, indice, "[data-todos]")
    verificar(f"{p.nombre} · {clave} · desmarcar TODOS deja todas las opciones sin marcar, sin aviso", not todos_marcado(p, indice) and marcadas(p, indice) == [], str(marcadas(p, indice)[:3]))
    comparar(f"{clave} con TODOS desmarcado (actúa como TODOS)", {})
    clic_en(p, indice, f'[data-op="{valores[-1]}"]')
    comparar(f"{clave} la opción elegida tiene prioridad", {clave: valores[-1]})
    reset_filtros(p)


def grupo_expandido(p, indice, gid):
    """Expande el grupo `gid` de un filtro jerárquico (si no lo está) y retorna su elemento."""
    ms = p.d.find_elements(By.CSS_SELECTOR, ".filtros .ms")[indice]
    p.abrir(indice)
    grupo = ms.find_element(By.CSS_SELECTOR, f'[data-g="{gid}"]').find_element(By.XPATH, "./ancestor::div[contains(@class,'ms-grupo')]")
    if p.js("const h = arguments[0].querySelector('.ms-hijos'); return !!h && h.hidden", grupo):
        grupo.find_element(By.CSS_SELECTOR, ".ms-expandir").click()
    return grupo


def grupos_visibles(p, indice):
    """Identificadores de los grupos visibles (con opciones disponibles) de un filtro jerárquico."""
    return p.js("""return [...document.querySelectorAll('.filtros .ms')[arguments[0]].querySelectorAll('.ms-grupo')]
        .filter(g => !g.hidden).map(g => g.dataset.grupo);""", indice)


def probar_filtro_universidades(p, comparar, indice, muestra):
    """Universidades: grupos, instituciones de cada grupo (por institución padre), selección de una, exclusión, selección vacía = TODAS y búsqueda."""
    cat = C["catalogos"]
    uninorte, mayor = str(cat["uninorte"]), [str(c) for c in cat["mayor_interes"]]
    grupos = {"uninorte": catalogos.GRUPO_UNINORTE, "mayor": catalogos.GRUPO_MAYOR_INTERES, "otras": catalogos.GRUPO_OTRAS}
    visibles = grupos_visibles(p, indice)
    verificar(f"{p.nombre} · universidades · grupos y búsqueda", p.js(
        "const ms = document.querySelectorAll('.filtros .ms')[arguments[0]]; return !!ms.querySelector('input[type=search]') && ms.querySelectorAll('.ms-grupo').length === 3", indice) and "otras" in visibles, str(visibles))
    for gid in [g for g in grupos if g in visibles]:
        aislar(p, indice, gid, "g")
        comparar(f"universidades={grupos[gid]}", {"universidades": ("grupo", grupos[gid])})
        verificar(f"{p.nombre} · universidades · solo el grupo {gid}: grupo marcado y TODAS desmarcada",
                  p.js("const ms = document.querySelectorAll('.filtros .ms')[arguments[0]]; return ms.querySelector(`[data-g='${arguments[1]}']`).checked && !ms.querySelector('[data-todos]').checked", indice, gid))
        reset_filtros(p)
    # Instituciones individuales (por institución padre): una muestra de cada grupo expandible
    for gid in [g for g in ("mayor", "otras") if g in visibles]:
        codigos = [c for c in opciones_filtro(p, indice) if (c in mayor) == (gid == "mayor") and c != uninorte]
        for c in (codigos[:2] + codigos[-1:] if muestra else codigos[::18])[:4]:
            grupo_expandido(p, indice, gid)
            aislar_selector(p, indice, f'[data-op="{c}"]')
            estado = p.js("const ms = document.querySelectorAll('.filtros .ms')[arguments[0]]; const g = ms.querySelector(`[data-g='${arguments[1]}']`); return { indet: g.indeterminate, marcado: g.checked };", indice, gid)
            comparar(f"universidad={c}", {"universidades": ("codigo", c)})
            verificar(f"{p.nombre} · universidad {c} · el grupo queda parcial o completo", estado["indet"] or estado["marcado"], str(estado))
            reset_filtros(p)
    # Excluir un grupo partiendo de TODAS y volver a marcarlo
    if "uninorte" in visibles:
        clic_opcion(p, indice, '[data-g="uninorte"]')
        verificar(f"{p.nombre} · universidades · desmarcar Uninorte desactiva TODAS", not todos_marcado(p, indice))
        comparar("universidades excepto Uninorte", {"universidades": ("excepto_codigos", [uninorte])})
        clic_opcion(p, indice, '[data-g="uninorte"]')
        verificar(f"{p.nombre} · universidades · al completar todas se activa TODAS", todos_marcado(p, indice))
        comparar("universidades tras volver a marcar", {})
        # La última opción se puede desmarcar: sin ninguna opción marcada el filtro actúa como TODAS y se restablece al cerrar
        aislar(p, indice, "uninorte", "g")
        clic_en(p, indice, '[data-g="uninorte"]')
        vacia = p.js("const ms = document.querySelectorAll('.filtros .ms')[arguments[0]]; return !ms.querySelector(\"[data-g='uninorte']\").checked && ![...ms.querySelectorAll('.ms-ops [data-op]')].some(i => i.checked) && !ms.querySelector('[data-todos]').checked", indice)
        verificar(f"{p.nombre} · universidades · desmarcar la última opción deja la selección vacía, sin aviso", vacia, "")
        comparar("universidades sin ninguna opción marcada (actúa como TODAS)", {})
        p.cerrar()
        verificar(f"{p.nombre} · universidades · al cerrar sin ninguna opción marcada vuelve TODAS", todos_marcado(p, indice))
        reset_filtros(p)
    # Búsqueda dentro del filtro
    p.abrir(indice)
    ms = p.d.find_elements(By.CSS_SELECTOR, ".filtros .ms")[indice]
    caja = ms.find_element(By.CSS_SELECTOR, "input[type=search]")
    lista = """const ms = document.querySelectorAll('.filtros .ms')[arguments[0]];
        return [...ms.querySelectorAll('.ms-op.hijo')].filter(l => l.style.display !== 'none' && !l.hidden).map(l => l.textContent.trim());"""
    con_norte = [v for v in p.js(lista, indice) if "NORTE" in v.upper().replace("Ó", "O")]   # instituciones disponibles que contienen "norte"
    caja.send_keys("norte")
    visibles_txt = p.js(lista, indice)
    verificar(f"{p.nombre} · universidades · búsqueda 'norte'", set(visibles_txt) == set(con_norte) and all("NORTE" in v.upper().replace("Ó", "O") for v in visibles_txt),
              f"{visibles_txt[:5]} vs {con_norte[:5]}")
    for _ in range(5):   # borra el texto con eventos de teclado (clear() no dispara el evento de búsqueda)
        caja.send_keys(Keys.BACKSPACE)
    p.cerrar()


def probar_filtro_programas(p, comparar, indice):
    """PROGRAMA ACADÉMICO: una opción por nombre de programa (sin universidad ni código), búsqueda y dirección por exclusión."""
    probar_filtro_plano(p, comparar, indice, "programas", True)
    opciones = opciones_filtro(p, indice)
    esperadas = set(PROG_MAPA.values())
    verificar(f"{p.nombre} · programas · una opción por nombre de programa", set(opciones) == esperadas and len(opciones) == len(esperadas), f"{len(opciones)} vs {len(esperadas)}")
    textos = p.js("""const ms = document.querySelectorAll('.filtros .ms')[arguments[0]];
        return [...ms.querySelectorAll('.ms-ops .ms-op')].map(l => [l.querySelector('input').dataset.op, l.querySelector('.ms-txt').textContent.trim()]);""", indice)
    instituciones = {re.sub(r"[\s-]+$", "", str(x)) for f in p.frames for x in f["NOMBRE_INSTITUCION"].dropna().unique()}
    con_universidad = [o for o in opciones if any(o.endswith(f" · {x}") for x in instituciones)]
    verificar(f"{p.nombre} · programas · las opciones muestran solo el nombre del programa (sin universidad ni código)",
              all(v == txt for v, txt in textos) and not con_universidad, f"{con_universidad[:2]} · {textos[:2]}")
    # Búsqueda por nombre dentro del panel
    nombre = opciones[len(opciones) // 3]
    p.abrir(indice)
    ms = p.d.find_elements(By.CSS_SELECTOR, ".filtros .ms")[indice]
    caja = ms.find_element(By.CSS_SELECTOR, "input[type=search]")
    caja.send_keys(nombre[:12])
    visibles = p.js("""const ms = document.querySelectorAll('.filtros .ms')[arguments[0]];
        return [...ms.querySelectorAll('.ms-ops .ms-op')].filter(l => l.style.display !== 'none' && !l.hidden).map(l => l.textContent.trim());""", indice)
    verificar(f"{p.nombre} · programas · búsqueda por nombre", bool(visibles) and all(norm_js(nombre[:12]) in norm_js(v) for v in visibles), f"{len(visibles)} visibles")
    for _ in range(12):
        caja.send_keys(Keys.BACKSPACE)
    p.cerrar()
    # Dirección: con casi todo marcado se escriben solo las excluidas ("!") y el estado se restaura al recargar
    reset_filtros(p)
    clic_op(p, indice, opciones[len(opciones) // 2])
    comparar("programas excepto uno", {"programas": ("excepto", opciones[len(opciones) // 2])})
    url = p.d.current_url
    verificar(f"{p.nombre} · programas · dirección por exclusión", "programa=%21" in url and len(url) < 400, url[-140:])
    antes = texto_conteo(p)
    p.d.refresh(); p.esperar_listo()
    verificar(f"{p.nombre} · programas · estado restaurado al recargar", texto_conteo(p) == antes and not todos_marcado(p, indice), antes)
    reset_filtros(p)


def probar_filtros(p, comparar, claves, muestra):
    """Prueba cada filtro con clics reales: opciones, exclusiones, TODOS, selección vacía y filtros jerárquicos."""
    for indice, clave in enumerate(claves):
        if clave == "fechas":
            continue
        if clave == "universidades":
            probar_filtro_universidades(p, comparar, indice, muestra)
        elif clave == "cine":
            probar_filtro_cine(p, comparar, indice, muestra)
        elif clave == "programas":
            probar_filtro_programas(p, comparar, indice)
        else:
            probar_filtro_plano(p, comparar, indice, clave, muestra)
        verificar(f"{p.nombre} · filtro {clave} probado", True)


def probar_filtro_cine(p, comparar, indice, muestra):
    """CINE jerárquico: campo amplio con sus campos específicos; selección de un grupo y de un campo; estado inicial con los 10 campos con más registros."""
    jerarquia = C["catalogos"]["cine_jerarquia"]
    verificar(f"{p.nombre} · CINE · primer nivel = campos amplios disponibles", p.js(
        "const ms = document.querySelectorAll('.filtros .ms')[arguments[0]]; return [...ms.querySelectorAll('.ms-grupo:not([hidden]) .ms-padre .ms-txt')].map(l => l.textContent.trim());", indice)
        == [a for a, _ in jerarquia if a in set(p.js("return [...document.querySelectorAll('.filtros .ms')[arguments[0]].querySelectorAll('.ms-grupo:not([hidden]) .ms-padre .ms-txt')].map(l => l.textContent.trim())", indice))], "")
    estado = p.js("const b = document.querySelectorAll('.filtros .ms')[arguments[0]].querySelector('.ms-btn'); return [b.textContent.trim(), b.classList.contains('con-valor')]", indice)
    verificar(f"{p.nombre} · CINE · al cargar la opción seleccionada es TODOS y no restringe los datos", estado[0] == "TODOS LOS CAMPOS DE CINE ESPECÍFICO" and not estado[1] and todos_marcado(p, indice), str(estado))
    amplios = [(i, a, ds) for i, (a, ds) in enumerate(jerarquia)]
    for i, amplio, especificos in (amplios[:2] if muestra else amplios):
        if f"a{i}" not in grupos_visibles(p, indice):
            continue
        aislar(p, indice, f"a{i}", "g")
        disp = set(opciones_filtro(p, indice))
        comparar(f"CINE amplio {amplio}", {"cine": ("varios", [d for d in especificos if d in disp])})
        for d in (especificos[:1] if muestra else especificos[::3]):
            if d not in disp:
                continue
            reset_filtros(p)
            grupo_expandido(p, indice, f"a{i}")
            aislar_selector(p, indice, f'.ms-hijos [data-op="{d}"]')
            comparar(f"CINE específico {d}", {"cine": d})
        reset_filtros(p)


def fechas_habilitadas(p):
    """Fechas que el selector de fechas permite elegir (modo FECHA), como conjunto de AAAA-MM-DD."""
    abrir_fechas(p, "fecha")
    r = p.js("""const fp = document.querySelector('.fs-cuerpo > div')._flatpickr;
        const f = (d) => (typeof d === 'string' ? d : fp.formatDate(d, 'Y-m-d'));
        const habilitadas = fp.config.disable && fp.config.disable.length && !(fp.config.enable || []).length ? [] : (fp.config.enable || []).map(f);
        return habilitadas;""")
    p.cerrar()
    return set(r)


def verificar_disponibles(p, nombre, filtro, busqueda=None, fechas=None, claves=None):
    """Las opciones de cada filtro coinciden con los valores compatibles con el resto de las selecciones (calculados en Python)."""
    for clave in (claves or p.claves):
        esperado = disponibles_esperados(p.frames, filtro, busqueda, clave, fechas)
        if clave == "fechas":
            mostrado = fechas_habilitadas(p)
        else:
            mostrado = set(opciones_filtro(p, p.claves.index(clave)))
        verificar(f"{p.nombre} · {nombre} · opciones de {clave} compatibles con la selección", mostrado == esperado,
                  f"{len(mostrado)} mostradas vs {len(esperado)} esperadas · sobran {sorted(mostrado - esperado)[:2]} · faltan {sorted(esperado - mostrado)[:2]}")


def probar_dependencias(p, comparar):
    """Filtros encadenados: cada selección recalcula las opciones disponibles de los demás filtros, incluidas las fechas."""
    iu = p.claves.index("universidades"); ip = p.claves.index("programas")
    verificar_disponibles(p, "estado inicial", {}, claves=[c for c in p.claves if c != "fechas"] + ["fechas"])
    # 1. Una universidad (de las "otras") restringe programas, departamentos, sectores, etc.
    codigos = [c for c in opciones_filtro(p, iu) if c not in {str(x) for x in C["catalogos"]["mayor_interes"]} | {str(C["catalogos"]["uninorte"])}]
    u = codigos[len(codigos) // 2]
    grupo_expandido(p, iu, "otras")
    aislar_selector(p, iu, f'[data-op="{u}"]')
    f1 = {"universidades": ("codigo", u)}
    comparar(f"universidad {u}", f1)
    verificar_disponibles(p, f"universidad {u}", f1)
    n_prog = len(opciones_filtro(p, ip))
    verificar(f"{p.nombre} · universidad {u} · el filtro de programas solo ofrece programas de esa universidad",
              0 < n_prog < len(set(PROG_MAPA.values())), f"{n_prog} programas")
    # 2. Un programa de esa universidad restringe además los demás filtros y las fechas
    prog = opciones_filtro(p, ip)[0]
    aislar(p, ip, prog)
    f2 = {"universidades": ("codigo", u), "programas": prog}
    comparar(f"universidad {u} + programa", f2)
    verificar_disponibles(p, "universidad + programa", f2)
    reset_filtros(p)
    # 3. Un programa cuyas fechas son pocas: el filtro de fechas solo habilita esas fechas
    frames = p.frames
    por_prog = {}
    for df in frames:
        for cod, f in zip(df.CODIGO_SNIES_DEL_PROGRAMA.astype(str), df.FECHA_DE_OBTENCION.astype(str)):
            por_prog.setdefault(PROG_MAPA.get(cod), set()).add(f)
    por_prog.pop(None, None)
    prog_poco = min(por_prog, key=lambda k: (len(por_prog[k]), k))
    aislar(p, ip, prog_poco)
    f3 = {"programas": prog_poco}
    comparar(f"programa con pocas fechas {prog_poco[:30]}", f3)
    habil = fechas_habilitadas(p)
    verificar(f"{p.nombre} · programa con pocas fechas · el filtro de fechas solo habilita fechas existentes del programa",
              habil == disponibles_esperados(frames, f3, None, "fechas") and len(habil) < len(p.fe), f"{len(habil)} habilitadas de {len(p.fe)}")
    # una fecha que no pertenece al programa no se puede elegir
    ajena = next(f for f in p.fe if f not in habil)
    abrir_fechas(p, "fecha")
    n = p.js("const f = document.querySelector('.fs-cuerpo > div')._flatpickr; f.setDate(arguments[0], false); return f.selectedDates.length;", ajena)
    verificar(f"{p.nombre} · programa con pocas fechas · una fecha ajena al programa no se puede seleccionar", n == 0, ajena)
    p.cerrar()
    reset_filtros(p)
    # 4. Una fecha restringe las opciones de los demás filtros a las compatibles con ella
    disp = sorted(disponibles_esperados(p.frames, {}, None, "fechas") & set(p.fe))
    fecha = disp[len(disp) // 2]
    abrir_fechas(p, "fecha")
    clic_dia(p, fecha)
    verificar_disponibles(p, f"fecha {fecha}", {}, fechas=[fecha], claves=[c for c in p.claves if c not in ("fechas", "programas", "universidades")] + ["programas"])
    reset_filtros(p)


def probar_busqueda(p, comparar):
    """
    Búsqueda parcial por programa, institución o código (sin distinguir mayúsculas ni tildes; cada palabra debe estar en alguno
    de los campos): se ejecuta con la lupa o con Enter. Casos de borde: espacios, texto largo, caracteres especiales y sin resultados.
    """
    caja = p.d.find_element(By.CSS_SELECTOR, ".buscar")
    lupa = p.d.find_element(By.CSS_SELECTOR, ".buscar-caja .buscar-btn")
    verificar(f"{p.nombre} · búsqueda · lupa dentro del campo, como botón",
              lupa.is_displayed() and lupa.tag_name == "button" and p.js("return !!arguments[0].querySelector('svg') && arguments[0].closest('.buscar-caja') === document.querySelector('.buscar').parentElement", lupa), "")
    verificar(f"{p.nombre} · búsqueda · texto del campo", caja.get_attribute("placeholder") == BUSCADOR, caja.get_attribute("placeholder"))
    vaciar = lambda: (caja.send_keys(Keys.CONTROL, "a"), caja.send_keys(Keys.BACKSPACE))  # noqa: E731
    base = p.frames[0] if len(p.frames) == 1 else NOV["nuevos"]   # un registro de la propia página (en Inicio, de Nuevos)
    codigo_prog = codigo_texto(base["CODIGO_SNIES_DEL_PROGRAMA"].iloc[0])
    antes = texto_conteo(p)
    caja.send_keys(codigo_prog); time.sleep(0.5)
    verificar(f"{p.nombre} · búsqueda · escribir no ejecuta la búsqueda", texto_conteo(p) == antes, texto_conteo(p))
    lupa.click(); p.esperar_listo()
    comparar(f"búsqueda del código {codigo_prog} (lupa)", {}, busqueda=codigo_prog)
    verificar(f"{p.nombre} · búsqueda · la dirección guarda la búsqueda", f"buscar={codigo_prog}" in p.d.current_url, p.d.current_url[-60:])
    verificar_disponibles(p, f"búsqueda {codigo_prog}", {}, busqueda=codigo_prog, claves=[c for c in p.claves if c in ("sectores", "departamentos", "modalidades", "fechas")])
    # Búsqueda parcial: cada caso se compara con el cálculo independiente; los que deben encontrar algo se verifican además
    nombre_prog = str(base["NOMBRE_DEL_PROGRAMA"].iloc[0]).strip()
    institucion = str(base["NOMBRE_INSTITUCION"].iloc[0]).strip()
    palabras = nombre_prog.split()
    casos = [
        ("prefijo del código", codigo_prog[:3], True), ("final del código", codigo_prog[-3:], True),
        ("nombre del programa en mayúsculas", nombre_prog.upper(), True),
        ("nombre del programa en minúsculas y sin tildes", norm_busqueda(nombre_prog), True),
        ("palabras en otro orden", " ".join(reversed(palabras)), True), ("una palabra de la institución", institucion.split()[0], True),
        ("código y palabra del programa", f"{codigo_prog} {palabras[0]}", True), ("espacios sobrantes", f"   {palabras[0]}    ", True),
        ("código de la institución padre", codigo_texto(base["CODIGO_INSTITUCION_PADRE"].iloc[0]), True), ("solo espacios", "     ", False),
        ("sin resultados", "zzzqxj", False), ("caracteres especiales", "%_'\"<>&\\", False), ("texto muy largo", "a" * 300, False),
    ]
    for etiqueta, texto, hallazgo in casos:
        vaciar(); caja.send_keys(texto, Keys.ENTER); p.esperar_listo()
        comparar(f"búsqueda: {etiqueta}", {}, busqueda=texto[:MAX_BUSQUEDA])
        if hallazgo:
            verificar(f"{p.nombre} · búsqueda parcial: {etiqueta} encuentra registros", not texto_conteo(p).startswith("0 "), texto_conteo(p))
    vaciar(); caja.send_keys("zzzqxj", Keys.ENTER); p.esperar_listo()
    verificar(f"{p.nombre} · búsqueda sin coincidencias: 0 registros", texto_conteo(p).startswith("0 "), texto_conteo(p))
    # Código de una seccional (no padre): coincide solo si aparece en alguno de los textos buscados
    seccionales = sorted({str(int(c)) for c in _historico_completo().CODIGO_INSTITUCION.dropna()} - {str(int(c)) for c in _historico_completo().CODIGO_INSTITUCION_PADRE.dropna()})
    if seccionales:
        vaciar(); caja.send_keys(seccionales[0], Keys.ENTER); p.esperar_listo()
        comparar(f"búsqueda de una seccional {seccionales[0]}", {}, busqueda=seccionales[0])
    # Vaciar el campo y ejecutar restablece
    vaciar(); caja.send_keys(Keys.ENTER); p.esperar_listo()
    comparar("búsqueda vacía", {})
    verificar(f"{p.nombre} · búsqueda vacía quita el filtro de la dirección", "buscar=" not in p.d.current_url, p.d.current_url[-60:])


def probar_combinaciones(p, comparar, es_inicio):
    """Búsqueda parcial combinada con otros filtros y restablecimiento con LIMPIAR FILTROS."""
    probar_busqueda(p, comparar)
    sectores = p.claves.index("sectores")
    aislar(p, 0, "mayor", "g")
    aislar(p, sectores, "PRIVADO")
    abrir_fechas(p, "anio")
    clic_valor_fecha(p, '[data-anio="2026"]')
    filtro = {"universidades": ("grupo", catalogos.GRUPO_MAYOR_INTERES), "sectores": "PRIVADO"}
    f2026 = [f for f in C["fechas_ejecucion"] if f.startswith("2026")]
    comparar("combinación mayor interés + privado + 2026", filtro, fechas=f2026)
    # la búsqueda por una institución de mayor interés se suma a la combinación
    cod = str(catalogos.MAYOR_INTERES[0])
    caja = p.d.find_element(By.CSS_SELECTOR, ".buscar")
    caja.send_keys(cod, Keys.ENTER); p.esperar_listo()
    comparar(f"combinación + búsqueda de la institución {cod}", filtro, busqueda=cod, fechas=f2026)
    reset_filtros(p)
    verificar(f"{p.nombre} · LIMPIAR FILTROS restablece todo",
              p.js("return document.querySelector('.buscar').value === '' && !document.querySelector('.ms-btn.con-valor') "
                   "&& [...document.querySelectorAll('.filtros .ms:not(.fs)')].every(m => m.querySelector('[data-todos]').checked)"))
    comparar("tras LIMPIAR FILTROS", {})


def volumen_esperado(tipo, filtro):
    """Registros del conjunto que alimenta la gráfica de CINE (ejecución más reciente en Inicio; todo el periodo en detalle), con los filtros salvo el de CINE."""
    base = historico(C["fechas_activos"][-1]) if tipo is None else NOV[tipo]
    return filtrar(base, filtro, None, CAMPOS_BUSQUEDA, omitir="cine")


def verificar_top_cine(p, tipo, nombre, filtro, seleccion=None):
    """
    La gráfica muestra, como máximo, 10 campos: con TODOS (seleccion=None) los 10 con más registros; con una selección, los marcados
    (los 10 con más registros de la selección si son más de 10), en orden decreciente de registros.
    """
    df = volumen_esperado(tipo, filtro)
    if seleccion is not None:
        df = df[df["CINE_F_2013_AC_CAMPO_ESPECIFIC"].isin(seleccion)]
    nombres = nombres_cine(p)
    conteo = df["CINE_F_2013_AC_CAMPO_ESPECIFIC"].value_counts()
    if seleccion is None:
        objetivo = min(CINE_MAX, len(conteo))
        ok = len(nombres) == objetivo and es_top(nombres, df, CINE_MAX)
    elif len(set(seleccion)) <= CINE_MAX:   # una selección corta muestra todos sus campos, tengan o no registros
        objetivo = len(set(seleccion))
        ok = set(nombres) == set(seleccion)
    else:
        objetivo = CINE_MAX
        ok = len(nombres) == CINE_MAX and set(nombres) <= set(seleccion) and es_top(nombres, df, CINE_MAX)
    verificar(f"{p.nombre} · CINE · {nombre} · muestra {objetivo} campos y son los de mayor número de registros", ok, f"{len(nombres)} series: {nombres[:3]}")
    cuentas = [int(conteo.get(n, 0)) for n in nombres]
    verificar(f"{p.nombre} · CINE · {nombre} · series ordenadas de mayor a menor número de registros", cuentas == sorted(cuentas, reverse=True), str(cuentas))
    verificar(f"{p.nombre} · CINE · {nombre} · nunca más de {CINE_MAX} series", len(nombres) <= CINE_MAX, str(len(nombres)))


def probar_cine_sync(p, tipo):
    """
    Campos de CINE específico: el estado inicial es TODOS (sin restringir los datos) y la gráfica muestra solo los 10 campos con
    más registros. El filtro superior y el desplegable de la gráfica comparten la selección: agregar o quitar un campo cambia solo
    esa selección; con más de 10 campos marcados la gráfica muestra los 10 con más registros de la selección.
    """
    cine = p.claves.index("cine")
    jerarquia = C["catalogos"]["cine_jerarquia"]
    amplios = [a for a, _ in jerarquia]
    gid_de = lambda campo: f"a{amplios.index([a for a, ds in jerarquia if campo in ds][0])}"  # noqa: E731
    base = historico(C["fechas_activos"][-1]) if tipo is None else NOV[tipo]
    orden, conteo = volumen_cine(base)
    sup = lambda: set(marcadas(p, cine))  # noqa: E731
    graf = lambda: marcados(p, "#cine-ctrl .ms")  # noqa: E731
    boton_sup = lambda: p.js("return document.querySelectorAll('.filtros .ms')[arguments[0]].querySelector('.ms-btn').textContent.trim()", cine)  # noqa: E731
    boton_graf = lambda: texto_boton(p, "#cine-ctrl .ms")  # noqa: E731
    TODOS = "TODOS LOS CAMPOS DE CINE ESPECÍFICO"
    # 1. Carga: TODOS marcado en ambos desplegables, 10 campos con más registros, sin tarjetas y sin restringir los datos
    todas = set(opciones_filtro(p, cine, False))
    verificar(f"{p.nombre} · CINE · al cargar ambos desplegables están en TODOS y con todos los campos marcados",
              boton_sup() == boton_graf() == TODOS and sup() == graf() == todas and todos_marcado(p, cine), f"{boton_sup()!r} · {boton_graf()!r}")
    verificar_top_cine(p, tipo, "estado inicial", {})
    verificar(f"{p.nombre} · CINE · sin tarjetas de selección: solo el desplegable en la parte superior de la gráfica",
              p.js("return document.querySelectorAll('.chips, .chip, #cine-ctrl select, #cine-ctrl .btn-primario').length") == 0
              and p.js("return document.querySelectorAll('#cine-ctrl .ms').length") == 1, "")
    esperado, mostrado = total_pagina(p, tipo, {})
    verificar(f"{p.nombre} · CINE · TODOS no restringe los datos de la página", esperado == mostrado, f"{mostrado} vs {esperado}")
    # 2. Con otros filtros, la gráfica sigue mostrando los 10 campos con más registros del resultado filtrado
    sectores, modalidades = p.claves.index("sectores"), p.claves.index("modalidades")
    aislar(p, sectores, "PRIVADO")
    verificar_top_cine(p, tipo, "con sector PRIVADO", {"sectores": "PRIVADO"})
    aislar(p, modalidades, "PRESENCIAL")
    f2 = {"sectores": "PRIVADO", "modalidades": "PRESENCIAL"}
    verificar_top_cine(p, tipo, "con sector y modalidad", f2)
    aislar(p, p.claves.index("universidades"), "mayor", "g")
    f3 = dict(f2, universidades=("grupo", catalogos.GRUPO_MAYOR_INTERES))
    verificar_top_cine(p, tipo, "con tres filtros", f3)
    reset_filtros(p)
    verificar(f"{p.nombre} · CINE · LIMPIAR FILTROS vuelve a TODOS", boton_sup() == TODOS and todos_marcado(p, cine), boton_sup())
    verificar_top_cine(p, tipo, "tras restablecer", {})
    # 3. Quitar el campo con más registros desde el filtro superior: queda el resto marcado y entra el siguiente en la gráfica
    visibles = [c for c in orden if c in todas]
    n_disp = len(set(opciones_filtro(p, cine)))
    quitado = visibles[0]
    grupo_expandido(p, cine, gid_de(quitado))
    clic_opcion(p, cine, f'[data-op="{quitado}"]')
    resto = sorted(todas - {quitado})
    n_vis = n_disp - 1   # el botón cuenta los campos marcados que están disponibles (los no disponibles se ocultan)
    verificar(f"{p.nombre} · CINE · quitar un campo deja exactamente los demás marcados en ambos desplegables",
              sup() == graf() == set(resto) and boton_sup() == boton_graf() == f"{n_vis} CAMPOS CINE", f"{len(sup())} marcados · {boton_sup()!r}")
    verificar_top_cine(p, tipo, "sin el campo con más registros", {}, seleccion=resto)
    verificar(f"{p.nombre} · CINE · el campo quitado deja de mostrarse", quitado not in nombres_cine(p), str(nombres_cine(p)[:3]))
    esperado, mostrado = total_pagina(p, tipo, {"cine": ("varios", resto)})
    verificar(f"{p.nombre} · CINE · la selección filtra toda la página", esperado == mostrado, f"{mostrado} vs {esperado}")
    # 4. TODOS desde el desplegable de la gráfica restablece la selección completa
    clic_cine_grafica(p, "[data-todos]")
    verificar(f"{p.nombre} · CINE · TODOS en la gráfica marca todos los campos en ambos desplegables", sup() == graf() == todas and boton_sup() == boton_graf() == TODOS, boton_sup())
    verificar_top_cine(p, tipo, "TODOS desde la gráfica", {})
    # 5. Elegir un solo campo (TODOS desmarcado): la gráfica muestra solo ese campo; agregar campos desde la gráfica agrega solo esos
    destino = visibles[1]
    grupo_expandido(p, cine, gid_de(destino))
    aislar_selector(p, cine, f'.ms-hijos [data-op="{destino}"]')
    verificar(f"{p.nombre} · CINE · elegir un campo con TODOS desmarcado deja un solo campo marcado y graficado", sup() == graf() == {destino} and nombres_cine(p) == [destino] and boton_sup() == destino,
              f"{nombres_cine(p)} · {boton_sup()!r}")
    seleccion = [destino]
    for c in [c for c in visibles if c != destino][:2]:
        expandir_cine_grafica(p, gid_de(c))
        clic_cine_grafica(p, f'[data-op="{c}"]')
        seleccion.append(c)
        verificar(f"{p.nombre} · CINE · agregar un campo en la gráfica agrega solo ese ({len(seleccion)} marcados, {len(seleccion)} series)",
                  sup() == graf() == set(seleccion) and set(nombres_cine(p)) == set(seleccion), f"{nombres_cine(p)}")
    esperado, mostrado = total_pagina(p, tipo, {"cine": ("varios", seleccion)})
    verificar(f"{p.nombre} · CINE · la selección de {len(seleccion)} campos filtra toda la página", esperado == mostrado, f"{mostrado} vs {esperado}")
    # 6. Más de 10 campos marcados: la gráfica muestra los 10 con más registros de la selección (la selección no se recorta)
    for c in [c for c in visibles if c not in seleccion][:10]:
        grupo_expandido(p, cine, gid_de(c))
        clic_opcion(p, cine, f'[data-op="{c}"]')
        seleccion.append(c)
    verificar(f"{p.nombre} · CINE · con {len(seleccion)} campos marcados la selección completa se conserva",
              sup() == graf() == set(seleccion) and boton_sup() == f"{len(seleccion)} CAMPOS CINE", f"{len(sup())} marcados · {boton_sup()!r}")
    verificar_top_cine(p, tipo, f"con {len(seleccion)} campos marcados", {}, seleccion=seleccion)
    esperado, mostrado = total_pagina(p, tipo, {"cine": ("varios", seleccion)})
    verificar(f"{p.nombre} · CINE · {len(seleccion)} campos marcados filtran toda la página", esperado == mostrado, f"{mostrado} vs {esperado}")
    # 7. TODOS desde el filtro superior
    clic_opcion(p, cine, "[data-todos]")
    verificar(f"{p.nombre} · CINE · TODOS vuelve a la selección completa", sup() == graf() == todas and boton_sup() == TODOS, boton_sup())
    verificar_top_cine(p, tipo, "TODOS desde el filtro superior", {})
    # 8. Se puede quitar la última opción marcada: sin ninguna opción actúa TODOS y al cerrar vuelve la selección completa
    destino = visibles[0]
    grupo_expandido(p, cine, gid_de(destino))
    aislar_selector(p, cine, f'.ms-hijos [data-op="{destino}"]')
    clic_en(p, cine, f'[data-op="{destino}"]')
    verificar(f"{p.nombre} · CINE · quitar la última opción marcada deja la selección vacía, sin aviso", sup() == set() and not todos_marcado(p, cine), f"{len(sup())} marcados")
    verificar_top_cine(p, tipo, "sin ninguna opción marcada (actúa como TODOS)", {})
    p.cerrar()
    verificar(f"{p.nombre} · CINE · al cerrar sin ninguna opción marcada vuelve TODOS con todos los campos", sup() == todas and todos_marcado(p, cine), f"{len(sup())} marcados")
    reset_filtros(p)
    # 9. Expandir y contraer categorías, y búsqueda sobre campo amplio y específico en el desplegable de la gráfica
    expandir_cine_grafica(p, "a0")
    amplio, especificos = jerarquia[0]
    abierto = p.js("return !document.querySelector('#cine-ctrl .ms-grupo .ms-hijos').hidden")
    p.d.find_element(By.CSS_SELECTOR, "#cine-ctrl .ms-grupo .ms-expandir").click()
    cerrado = p.js("return document.querySelector('#cine-ctrl .ms-grupo .ms-hijos').hidden")
    verificar(f"{p.nombre} · CINE · expandir y contraer categorías en la gráfica", abierto and cerrado, f"{abierto} · {cerrado}")
    caja = p.d.find_element(By.CSS_SELECTOR, "#cine-ctrl input[type=search]")
    caja.send_keys(amplio[:8])
    grupos_txt = p.js("return [...document.querySelectorAll('#cine-ctrl .ms-grupo')].filter(g => g.style.display !== 'none' && !g.hidden).map(g => g.querySelector('.ms-txt').textContent.trim())")
    verificar(f"{p.nombre} · CINE · búsqueda por campo amplio", amplio in grupos_txt or not grupos_txt, str(grupos_txt[:3]))
    for _ in range(8):
        caja.send_keys(Keys.BACKSPACE)
    visibles = [e for e in especificos if e in set(opciones_filtro(p, cine))]
    if visibles:
        especifico = visibles[-1]
        prefijo = especifico[:10].strip()
        caja.send_keys(prefijo)
        hijos = p.js("return [...document.querySelectorAll('#cine-ctrl .ms-op.hijo')].filter(l => l.style.display !== 'none' && !l.hidden && !l.closest('.ms-hijos').hidden).map(l => l.querySelector('.ms-txt').textContent.trim())")
        verificar(f"{p.nombre} · CINE · búsqueda por campo específico", especifico in hijos and all(norm_js(prefijo) in norm_js(h) for h in hijos), str(hijos[:3]))
        for _ in range(len(prefijo)):
            caja.send_keys(Keys.BACKSPACE)
    p.cerrar()
    # 7. LIMPIAR FILTROS vuelve al estado inicial
    reset_filtros(p)
    verificar(f"{p.nombre} · CINE · al restablecer vuelve TODOS con los {CINE_MAX} campos con más registros", es_top(nombres_cine(p), base, CINE_MAX) and boton_sup() == TODOS, boton_sup())


CLAVES_BASE = ["universidades", "programas", "departamentos", "sectores", "modalidades", "cine", "divisiones"]
CLAVES_PAGINA = {"index": CLAVES_BASE + ["fechas"], "nuevos": CLAVES_BASE + ["fechas"], "inactivos": CLAVES_BASE + ["fechas"],
                 "modificados": CLAVES_BASE + ["cambios", "fechas"]}


def probar_orden_filtros(d, base):
    """Barra de filtros: búsqueda con lupa y luego Universidades, Programas, Departamentos, Sectores, Modalidades, CINE, Divisiones, (Cambios) y Fechas."""
    claves_txt = {"universidades": "UNIVERSIDADES", "programas": "PROGRAMAS", "departamentos": "DEPARTAMENTOS", "sectores": "SECTORES",
                  "modalidades": "MODALIDADES", "cine": "CAMPOS DE CINE", "divisiones": "DIVISIONES", "cambios": "CAMBIOS", "fechas": "FECHAS"}
    for pagina, claves in CLAVES_PAGINA.items():
        d.get("about:blank")
        q = Pagina(d, base, f"{pagina}.html")
        info = q.js("""const f = document.querySelector('.filtros');
            const hijos = [...f.children].filter(e => !e.classList.contains('filtros-toggle'));
            return { primero: hijos[0].className, placeholder: hijos[0].querySelector('input').placeholder, lupa: !!hijos[0].querySelector('.buscar-btn'),
                     botones: hijos.slice(1).filter(e => e.classList.contains('ms')).map(e => e.querySelector('.ms-btn').textContent.trim()) };""")
        verificar(f"orden de filtros · {pagina} · primero la búsqueda con lupa", info["primero"] == "buscar-caja" and info["placeholder"] == BUSCADOR and info["lupa"], json.dumps(info))
        coincide = len(info["botones"]) == len(claves) and all(claves_txt[c] in b for c, b in zip(claves, info["botones"]))
        verificar(f"orden de filtros · {pagina} · de izquierda a derecha: {', '.join(claves)}", coincide, str(info["botones"]))


def probar_persistencia(d, base):
    """Los filtros se conservan al cambiar de apartado mientras sigan siendo válidos y se recalculan cuando no lo son."""
    anio = [f for f in C["fechas_ejecucion"] if f.startswith("2026")]
    d.get("about:blank")
    q = Pagina(d, base, "index.html")
    q.nombre = "persistencia"; q.claves = CLAVES_PAGINA["index"]
    aislar(q, q.claves.index("sectores"), "PRIVADO")
    aislar(q, q.claves.index("modalidades"), "PRESENCIAL")
    abrir_fechas(q, "anio"); clic_valor_fecha(q, '[data-anio="2026"]')
    filtro = {"sectores": "PRIVADO", "modalidades": "PRESENCIAL"}
    recorrido = ["nuevos", "modificados", "inactivos", "index", "nuevos"]
    for destino in recorrido:
        enlace = d.find_element(By.CSS_SELECTOR, f'.nav a[href^="{destino}.html"]')
        enlace.click(); q.esperar_listo()
        q.claves = CLAVES_PAGINA[destino]
        textos = q.js("return [...document.querySelectorAll('.filtros .ms > .ms-btn')].map(b => b.textContent.trim())")
        verificar(f"persistencia · {destino} · sector, modalidad y fecha se conservan",
                  "PRIVADO" in textos[q.claves.index("sectores")] and "PRESENCIAL" in textos[q.claves.index("modalidades")] and "AÑO 2026" in textos[q.claves.index("fechas")], str(textos))
        if destino == "index":
            usar_mapa_programas([_historico_completo(), *NOV.values()])
            comparar_inicio(q, "persistencia · inicio", filtro, fechas=anio)
        else:
            usar_mapa_programas([NOV[destino]])
            comparar_detalle(q, destino, "persistencia", filtro, fechas=anio)
    # Una selección que no existe en el nuevo apartado se recalcula: el programa de Nuevos no está en Inactivos
    d.get("about:blank")
    q = Pagina(d, base, "nuevos.html")
    q.nombre = "persistencia"; q.claves = CLAVES_PAGINA["nuevos"]
    usar_mapa_programas([NOV["nuevos"]])
    etiquetas_nuevos = set(PROG_MAPA.values())
    usar_mapa_programas([NOV["inactivos"]])
    etiquetas_inactivos = set(PROG_MAPA.values())
    usar_mapa_programas([NOV["nuevos"]])
    solo_nuevos = sorted(etiquetas_nuevos - etiquetas_inactivos)[0]
    aislar(q, q.claves.index("programas"), solo_nuevos)
    aislar(q, q.claves.index("sectores"), "PRIVADO")
    q.d.find_element(By.CSS_SELECTOR, '.nav a[href^="inactivos.html"]').click(); q.esperar_listo()
    q.claves = CLAVES_PAGINA["inactivos"]
    usar_mapa_programas([NOV["inactivos"]])
    textos = q.js("return [...document.querySelectorAll('.filtros .ms > .ms-btn')].map(b => b.textContent.trim())")
    verificar("persistencia · programa inexistente en el apartado: se restablece y el resto se conserva",
              textos[q.claves.index("programas")] == "TODOS LOS PROGRAMAS ACADÉMICOS" and "PRIVADO" in textos[q.claves.index("sectores")], str(textos[:5]))
    comparar_detalle(q, "inactivos", "persistencia · inactivos sin el programa", {"sectores": "PRIVADO"})
    # La búsqueda por código también viaja entre apartados (parcial)
    codigo = str(NOV["nuevos"]["CODIGO_SNIES_DEL_PROGRAMA"].iloc[0])
    caja = q.d.find_element(By.CSS_SELECTOR, ".buscar")
    caja.send_keys(codigo, Keys.ENTER); q.esperar_listo()
    q.d.find_element(By.CSS_SELECTOR, '.nav a[href^="nuevos.html"]').click(); q.esperar_listo()
    verificar("persistencia · la búsqueda por código se conserva al cambiar de apartado", q.js("return document.querySelector('.buscar').value") == codigo, "")
    usar_mapa_programas([NOV["nuevos"]])
    comparar_detalle(q, "nuevos", "persistencia · búsqueda", {"sectores": "PRIVADO"}, busqueda=codigo)
    verificar("persistencia · errores de consola", not q.errores(), str(q.errores()[:3]))


def probar_rendimiento(p):
    """Tiempo de carga y de aplicación de un filtro."""
    t0 = time.time(); clic_opcion(p, 0, '[data-g="otras"]'); dt_ = time.time() - t0
    reset_filtros(p)
    verificar(f"{p.nombre} · rendimiento", p.carga < 15 and dt_ < 5, f"carga inicial {p.carga:.1f}s · filtro {dt_:.2f}s")


def probar_inicio_sin_tabla(d, base):
    """Inicio no tiene tabla de programas activos ni descarga copias del histórico."""
    d.get(f"{base}/index.html?sin_tabla=1")
    fin = time.time() + 30
    while time.time() < fin and not d.execute_script("return !!(document.getElementById('g-activos') || {}).data"):
        time.sleep(0.1)
    time.sleep(1.5)
    sin_tabla = d.execute_script("return !document.getElementById('tabla') && !document.getElementById('t-tabla')")
    descargas = d.execute_script("return performance.getEntriesByType('resource').filter(e => e.name.includes('data/historico/')).length")
    verificar("inicio · sin tabla de programas activos ni descargas del histórico", sin_tabla and descargas == 0, f"tabla ausente {sin_tabla} · {descargas} descargas")
    # Librerías, tipografía y datos se sirven desde el propio sitio: ninguna solicitud a terceros
    for pagina in ("index.html", "modificados.html"):
        if pagina != "index.html":
            d.get(f"{base}/{pagina}"); time.sleep(2)
        externos = d.execute_script("return performance.getEntriesByType('resource').map(e => e.name).filter(u => !u.startsWith(location.origin))")
        listo = d.execute_script("return typeof Plotly !== 'undefined' && typeof flatpickr !== 'undefined' && !!document.querySelector('.grafica .main-svg')")
        verificar(f"{pagina} · sin solicitudes a terceros (Plotly y flatpickr locales)", not externos and listo, f"{externos[:3]} · librerías {listo}")


def consistencia_datos():
    """Los datos publicados en docs/data coinciden con los archivos fuente (Historico/ y Novedades/)."""
    h = historico_fuente.leer(["FECHA_DE_OBTENCION"])
    por_fecha = h["FECHA_DE_OBTENCION"].dt.strftime("%Y-%m-%d").value_counts().to_dict()
    verificar("datos · ejecuciones del histórico en el Dashboard", sorted(por_fecha) == C["fechas_activos"], f"{len(por_fecha)} vs {len(C['fechas_activos'])}")
    verificar("datos · sin copias del histórico publicadas (docs/data/historico)", not (DOCS / "data" / "historico").exists()
              and "historico_fechas" not in C)
    act = leer_js("activos.js")
    n = len(C["fechas_activos"]); conteo = [0] * n
    for rangos in act["rangos"]:
        for a, b in rangos:
            for i in range(a, b + 1):
                conteo[i] += 1
    verificar("datos · versiones de activos vs histórico", conteo == [por_fecha[f] for f in C["fechas_activos"]], "")
    for t in NOV:
        fuente = pd.read_parquet(ROOT / "Novedades" / f"{t.capitalize()}.parquet")
        verificar(f"datos · {t} (Novedades vs Dashboard)", len(fuente) == len(NOV[t]), f"{len(fuente)} vs {len(NOV[t])}")
    k = C["kpis"]; u = C["ultima_ejecucion"]
    verificar("datos · KPIs de la última ejecución",
              k["nuevos"] == int((NOV["nuevos"].FECHA_DE_OBTENCION == u).sum()) and k["inactivos"] == int((NOV["inactivos"].FECHA_DE_OBTENCION == u).sum())
              and k["modificados"] == int((NOV["modificados"].FECHA_DE_OBTENCION == u).sum()) and k["activos"] == por_fecha[C["fechas_activos"][-1]], json.dumps(k))
    # Catálogos del filtro de universidades y del filtro jerárquico de CINE: cubren todo lo que aparece en los datos
    cat = C["catalogos"]
    todo = historico_fuente.leer(["CODIGO_INSTITUCION", "CODIGO_INSTITUCION_PADRE", "CINE_F_2013_AC_CAMPO_ESPECIFIC"])
    codigos = set(todo["CODIGO_INSTITUCION_PADRE"].dropna().astype(int).astype(str))
    verificar("datos · catálogo de instituciones (por institución padre) cubre las del histórico", codigos <= set(cat["instituciones"]), str(sorted(codigos - set(cat["instituciones"]))[:5]))
    verificar("datos · el catálogo no lista las seccionales aparte", not (set(todo["CODIGO_INSTITUCION"].dropna().astype(int).astype(str)) - codigos) & set(cat["instituciones"]), "")
    especificos = {x for _, ds in cat["cine_jerarquia"] for x in ds}
    verificar("datos · jerarquía de CINE cubre los campos específicos del histórico y las novedades",
              set(todo["CINE_F_2013_AC_CAMPO_ESPECIFIC"].dropna()) | {x for t in NOV for x in NOV[t]["CINE_F_2013_AC_CAMPO_ESPECIFIC"].dropna()} <= especificos, "")
    verificar("datos · columnas de las tablas sin REACTIVADO_POSTERIORMENTE", all("REACTIVADO_POSTERIORMENTE" not in NOV[t].columns for t in NOV), "")
    # Modificados: un registro por programa y ejecución, con todos sus cambios en CAMBIO_DETECTADO (sin TIPO_CAMBIO_DETECTADO)
    mod = NOV["modificados"]
    fuente = pd.read_parquet(ROOT / "Novedades" / "Modificados.parquet")
    verificar("datos · modificados · un solo registro por programa y ejecución", not mod.duplicated(["CODIGO_SNIES_DEL_PROGRAMA", "FECHA_DE_OBTENCION"]).any(), "")
    verificar("datos · modificados · sin la columna TIPO_CAMBIO_DETECTADO ni en el archivo fuente ni en el Dashboard",
              "TIPO_CAMBIO_DETECTADO" not in mod.columns and "TIPO_CAMBIO_DETECTADO" not in fuente.columns, "")
    verificar("datos · modificados · CAMBIO_DETECTADO con el formato 'TIPO: anterior → nuevo | TIPO: anterior → nuevo' en el orden de los tipos",
              all(catalogos.unir_cambios(catalogos.separar_cambios(x)) == x and len(catalogos.separar_cambios(x)) > 0 for x in mod["CAMBIO_DETECTADO"]), "")
    verificar("datos · modificados · CAMBIO_DETECTADO del Dashboard igual al del archivo fuente", sorted(fuente["CAMBIO_DETECTADO"]) == sorted(mod["CAMBIO_DETECTADO"]), "")
    # Tipos de cambio: MUNICIPIO DE OFERTA ya no se usa; DEPARTAMENTO DE OFERTA y COSTO DE MATRICULA sí
    en_datos = {x for ts in mod["_TC"] for x in ts}
    verificar("datos · modificados · sin MUNICIPIO DE OFERTA en los datos ni en el catálogo", not mod["CAMBIO_DETECTADO"].str.contains("MUNICIPIO").any()
              and not any("MUNICIPIO" in x for x in C["catalogos"]["tipos_cambio"]), "")
    verificar("datos · modificados · los tipos de cambio del catálogo son los vigentes y los de los datos están en él",
              C["catalogos"]["tipos_cambio"] == list(catalogos.TIPOS_CAMBIO) and en_datos <= set(catalogos.TIPOS_CAMBIO)
              and {"DEPARTAMENTO DE OFERTA", "COSTO DE MATRICULA"} <= en_datos, str(sorted(en_datos)))
    verificar_cambios_contra_el_historico(mod)


def verificar_cambios_contra_el_historico(mod):
    """
    Cada cambio de DEPARTAMENTO DE OFERTA y de COSTO DE MATRICULA de Modificados es real según el histórico: el valor nuevo es el de la
    ejecución, el anterior es el último valor informado antes y son distintos (el departamento, sin considerar la puntuación).
    Calculado de forma independiente con Historico/.
    """
    cols = ["FECHA_DE_OBTENCION", "CODIGO_SNIES_DEL_PROGRAMA", "DEPARTAMENTO_OFERTA_PROGRAMA", "COSTO_MATRICULA_ESTUD_NUEVOS"]
    h = historico_fuente.leer(cols)
    h["f"] = pd.to_datetime(h["FECHA_DE_OBTENCION"]).dt.strftime("%Y-%m-%d")
    h = h.drop_duplicates(["f", "CODIGO_SNIES_DEL_PROGRAMA"]).sort_values("f")
    por_programa = {c: g for c, g in h.groupby("CODIGO_SNIES_DEL_PROGRAMA")}
    clave = lambda v: re.sub(r"[^A-Z0-9Ñ]", "", str(v).upper())  # noqa: E731
    numero = lambda v: str(int(float(v))) if float(v).is_integer() else str(float(v))  # noqa: E731
    columnas = {"DEPARTAMENTO DE OFERTA": ("DEPARTAMENTO_OFERTA_PROGRAMA", clave), "COSTO DE MATRICULA": ("COSTO_MATRICULA_ESTUD_NUEVOS", numero)}
    revisados, malos = {t: 0 for t in columnas}, []
    for f, cod, texto in zip(mod["FECHA_DE_OBTENCION"], mod["CODIGO_SNIES_DEL_PROGRAMA"].astype(int), mod["CAMBIO_DETECTADO"]):
        for tipo, anterior, nuevo in catalogos.separar_cambios(texto):
            if tipo not in columnas:
                continue
            col, norm = columnas[tipo]
            g = por_programa.get(cod)
            revisados[tipo] += 1
            if g is None or f not in set(g["f"]):
                malos.append((f, cod, tipo, "la ejecución no está en el histórico")); continue
            valor = g.loc[g["f"] == f, col].iloc[0]
            previos = g.loc[(g["f"] < f) & g[col].notna(), col]
            if pd.isna(valor) or previos.empty or norm(valor) != norm(nuevo) or norm(previos.iloc[-1]) != norm(anterior) or norm(anterior) == norm(nuevo):
                malos.append((f, cod, tipo, f"{anterior} → {nuevo} vs histórico {previos.iloc[-1] if len(previos) else None} → {valor}"))
    verificar(f"datos · modificados · {revisados['DEPARTAMENTO DE OFERTA']} cambios de departamento y {revisados['COSTO DE MATRICULA']} de costo coinciden con el histórico",
              not malos and all(revisados.values()), f"{len(malos)} discrepancias: {malos[:3]}")


def probar_ejecucion_sin_registros(d, base):
    """
    Una ejecución sin registros del apartado (p. ej., sin programas nuevos) es un resultado válido: al elegirla se conserva
    la fecha y se muestra cero, igual que la tarjeta de Inicio; no se reemplaza por todas las fechas.
    """
    for tipo in ("nuevos", "modificados", "inactivos"):
        con = set(NOV[tipo]["FECHA_DE_OBTENCION"])
        vacias = [f for f in C["fechas_ejecucion"] if f >= min(con) and f not in con]
        if not vacias:
            continue
        f = vacias[-1]
        texto = f"{f[8:10]}/{f[5:7]}/{f[:4]}"
        d.get("about:blank")
        q = Pagina(d, base, f"{tipo}.html#fecha={f}")
        q.nombre = tipo
        comparar_detalle(q, tipo, "ejecución sin registros", {}, fechas=[f])
        verificar(f"{tipo} · ejecución sin registros · conserva la fecha elegida",
                  d.current_url.endswith(f"#fecha={f}") and etiqueta_fechas(q) == texto, f"{d.current_url} · {etiqueta_fechas(q)}")
        marcada = q.js("document.querySelector('.fs-btn').click(); const x = [...document.querySelectorAll('.fs .flatpickr-day.selected')].map(e => e.textContent);"
                       "document.querySelector('.fs-btn').click(); return x;")
        verificar(f"{tipo} · ejecución sin registros · el calendario la muestra marcada", marcada == [str(int(f[8:10]))], str(marcada))
        # Desde Inicio, la tarjeta lleva esa misma fecha y el apartado muestra el mismo cero
        d.get("about:blank")
        Pagina(d, base, f"index.html#fecha={f}")
        d.find_element(By.CSS_SELECTOR, f".kpi.k-{tipo}").click(); time.sleep(0.5); q.esperar_listo()
        comparar_detalle(q, tipo, "ejecución sin registros desde la tarjeta de Inicio", {}, fechas=[f])
        d.find_element(By.CSS_SELECTOR, ".fs-quitar").click(); time.sleep(0.5); q.esperar_listo()
        comparar_detalle(q, tipo, "ejecución sin registros · restablecer fechas", {})
        verificar(f"{tipo} · ejecución sin registros · errores de consola", not q.errores(), str(q.errores()[:3]))


def probar_url(d, base):
    """Filtros en la dirección: carga, normalización, recarga, cambio de apartado, edición manual y limpieza."""
    ultima = C["ultima_ejecucion"]
    mes = ultima[:7]
    desde_mes, hasta_mes = f"{mes}-01", str((pd.Timestamp(f"{mes}-01") + pd.offsets.MonthEnd(0)).date())
    otras = ("grupo", catalogos.GRUPO_OTRAS)
    mod_mes = NOV["modificados"][NOV["modificados"].FECHA_DE_OBTENCION.str.startswith(mes)]
    cambio = mod_mes["_TC"].explode().value_counts().index[0]   # un registro puede tener varios tipos de cambio

    # Carga directa con filtros (incluido un valor inexistente, que debe descartarse)
    d.get("about:blank")
    q = Pagina(d, base, f"modificados.html#universidad=otras&sector=PRIVADO&mes={mes}&cambio={cambio.replace(' ', '+')}&division=NO_EXISTE")
    q.nombre = "url"
    filtro = {"universidades": otras, "sectores": "PRIVADO", "cambios": cambio}
    comparar_detalle(q, "modificados", "url · carga directa", filtro, fechas=rango(desde_mes, hasta_mes))
    verificar("url · valor inexistente descartado", "NO_EXISTE" not in d.current_url, d.current_url)
    verificar("url · selector de fechas restaurado", q.js("return document.querySelector('.fs-btn span').textContent").endswith(mes[:4]),
              q.js("return document.querySelector('.fs-btn span').textContent"))
    d.refresh(); q.esperar_listo()
    comparar_detalle(q, "modificados", "url · tras recargar", filtro, fechas=rango(desde_mes, hasta_mes))
    # Cambio de apartado: se conservan los filtros comunes, no el tipo de cambio (propio de Modificados)
    enlace = d.find_element(By.CSS_SELECTOR, '.nav a[href^="nuevos.html"]')
    href = enlace.get_attribute("href")
    verificar("url · menú conserva filtros comunes", "universidad=otras" in href and "sector=PRIVADO" in href and f"mes={mes}" in href, href)
    verificar("url · menú no arrastra el tipo de cambio", "cambio=" not in href, href)
    enlace.click(); q.esperar_listo()
    comparar_detalle(q, "nuevos", "url · tras cambiar de apartado", {"universidades": otras, "sectores": "PRIVADO"}, fechas=rango(desde_mes, hasta_mes))
    # Edición manual de la dirección en la misma página (evento hashchange)
    d.get(f"{base}/nuevos.html#fecha={ultima}"); time.sleep(0.5); q.esperar_listo()
    comparar_detalle(q, "nuevos", "url · edición manual", {}, fechas=[ultima])
    d.get(f"{base}/nuevos.html#fecha=2099-01-01&sector=INVALIDO"); time.sleep(0.5); q.esperar_listo()
    verificar("url · parámetros inválidos ignorados", d.current_url.endswith("nuevos.html"), d.current_url)
    comparar_detalle(q, "nuevos", "url · tras parámetros inválidos", {})
    # Inicio: rango + universidad, enlaces de las tarjetas, búsqueda y LIMPIAR FILTROS
    fe = C["fechas_ejecucion"]
    d.get("about:blank")
    p = Pagina(d, base, f"index.html#desde={fe[-5]}&hasta={fe[-1]}&universidad=uninorte")
    p.nombre = "url"
    uni = {"universidades": ("grupo", catalogos.GRUPO_UNINORTE)}
    comparar_inicio(p, "url · inicio con rango", uni, fechas=rango(fe[-5], fe[-1]))
    href = d.find_element(By.CSS_SELECTOR, ".kpi.k-nuevos").get_attribute("href")
    verificar("url · tarjeta KPI conserva filtros", "universidad=uninorte" in href and f"desde={fe[-5]}" in href, href)
    d.find_element(By.CSS_SELECTOR, ".buscar").send_keys("derecho", Keys.ENTER)   # la búsqueda se ejecuta con Enter o con la lupa
    time.sleep(0.5); p.esperar_listo()
    verificar("url · búsqueda guardada", "buscar=derecho" in d.current_url, d.current_url)
    reset_filtros(p)
    verificar("url · LIMPIAR FILTROS deja la dirección sin filtros", d.current_url.endswith("index.html"), d.current_url)
    # Selección múltiple en la dirección: varias fechas, meses y años, y un filtro con exclusiones
    a, b = fe[-1], fe[-3]
    d.get("about:blank")
    p = Pagina(d, base, f"index.html#fecha={a}&fecha={b}")
    p.nombre = "url"
    comparar_inicio(p, "url · varias fechas", {}, fechas=[a, b])
    meses = sorted({f[:7] for f in fe})
    d.get("about:blank")
    p = Pagina(d, base, f"index.html#mes={meses[-5]}&mes={meses[-3]}&anio=1999")
    p.nombre = "url"
    comparar_inicio(p, "url · varios meses", {}, fechas=[f for f in fe if f[:7] in (meses[-5], meses[-3])])
    anios = sorted({f[:4] for f in fe})
    d.get("about:blank")
    p = Pagina(d, base, f"index.html#anio={anios[0]}&anio={anios[-1]}")
    p.nombre = "url"
    comparar_inicio(p, "url · varios años", {}, fechas=[f for f in fe if f[:4] in (anios[0], anios[-1])])
    d.get("about:blank")
    p = Pagina(d, base, "index.html#universidad=uninorte&universidad=mayor")
    p.nombre = "url"
    comparar_inicio(p, "url · grupos de universidades",
                    {"universidades": ("codigos", [catalogos.UNINORTE, *catalogos.MAYOR_INTERES])})
    verificar("url · errores de consola", not p.errores(), str(p.errores()[:3]))


def probar_fecha_unica(d, base):
    """
    Una sola fecha (enlaces del correo: #fecha=AAAA-MM-DD): las gráficas de línea muestran el punto y el eje indica
    esa fecha. En Inicio, un periodo sin descargas de activos no debe mostrar la fecha de la última descarga.
    """
    ultima = C["ultima_ejecucion"]
    for pagina, grafica in (("nuevos.html", "g-evolucion"), ("modificados.html", "g-evolucion"), ("index.html", "g-activos")):
        d.get("about:blank")
        q = Pagina(d, base, f"{pagina}#fecha={ultima}")
        info = q.js("const g = document.getElementById(arguments[0]); return g && g.data ? "
                    "{modo: g.data[0].mode, puntos: g.data[0].x.length, ticks: g.layout.xaxis.ticktext} : null", grafica)
        verificar(f"fecha única · {pagina} · el punto se dibuja",
                  bool(info) and info["puntos"] == 1 and "markers" in info["modo"], json.dumps(info))
        verificar(f"fecha única · {pagina} · el eje muestra la fecha",
                  bool(info) and info["ticks"] == [f"{ultima[8:10]}/{ultima[5:7]}/{ultima[:4]}"], json.dumps(info))
        verificar(f"fecha única · {pagina} · errores de consola", not q.errores(), str(q.errores()[:3]))
    solo_novedades = sorted(set(C["fechas_ejecucion"]) - set(C["fechas_activos"]))
    if solo_novedades:
        d.get("about:blank")
        q = Pagina(d, base, f"index.html#fecha={solo_novedades[0]}")
        fechas = q.js("return [...document.querySelectorAll('[data-fecha-corte]')].map(e => e.textContent)")
        verificar("periodo sin descargas de activos · no se muestra la fecha de otra descarga",
                  fechas and all(f == "–" for f in fechas), str(fechas))


def probar_consistencia_visual(d, base):
    """Etiquetas y estados interactivos homogéneos: la tabla usa las mismas etiquetas que el filtro y el correo; todos los botones reaccionan al cursor."""
    from selenium.webdriver.common.action_chains import ActionChains
    d.get("about:blank")
    q = Pagina(d, base, "modificados.html")
    columnas = q.js("return [...document.querySelectorAll('#tabla th')].map(t => t.dataset.c)")
    celdas = q.js("const j = [...document.querySelectorAll('#tabla th')].findIndex(t => t.dataset.c === 'CAMBIO_DETECTADO');"
                  "return [...new Set([...document.querySelectorAll('#tabla tbody tr')].map(tr => tr.children[j].textContent))];")
    tipos = set(catalogos.TIPOS_CAMBIO)
    verificar("consistencia · CAMBIO_DETECTADO de la tabla con todos los cambios del programa (tipos del filtro y del correo)",
              "TIPO_CAMBIO_DETECTADO" not in columnas and bool(celdas) and all(set(catalogos.tipos_de_cambio(c)) and set(catalogos.tipos_de_cambio(c)) <= tipos for c in celdas), str(celdas[:2]))
    opciones = set(q.js("const m = [...document.querySelectorAll('.filtros .ms')].find(x => x.querySelector('.ms-btn').textContent.includes('CAMBIOS')); return m ? [...m.querySelectorAll('.ms-ops [data-op]')].map(i => i.dataset.op) : [];"))
    verificar("consistencia · el filtro de cambios ofrece los tipos de cambio de los datos", opciones == {x for ts in NOV["modificados"]["_TC"] for x in ts}, str(opciones))
    for nombre, selector in (("filtro desplegable", ".filtros .ms-btn"), ("botón", ".filtros .btn-limpiar"), ("descarga", "#tabla [data-descargar]")):
        el = q.d.find_element(By.CSS_SELECTOR, selector)
        q.js("arguments[0].scrollIntoView({block: 'center'});", el)
        antes = q.js("return getComputedStyle(arguments[0]).backgroundColor", el)
        ActionChains(d).move_to_element(el).perform(); time.sleep(0.15)
        despues = q.js("return getComputedStyle(arguments[0]).backgroundColor", el)
        verificar(f"consistencia · {nombre} cambia de aspecto al pasar el cursor", antes != despues, f"{antes} → {despues}")
    verificar("consistencia · errores de consola", not q.errores(), str(q.errores()[:3]))


def probar_movil(d, base):
    """Pantalla angosta (390 px): leyendas debajo del gráfico (con el total de cada serie completo) y etiquetas del eje X sin superposición."""
    # El navegador sin interfaz no reduce la ventana por debajo de ~500 px: el ancho de 390 px se fija con la emulación de pantalla
    d.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {"width": 390, "height": 900, "deviceScaleFactor": 2, "mobile": True})
    try:
        for pagina in ("index.html", "modificados.html"):
            d.get("about:blank")
            q = Pagina(d, base, pagina)
            info = q.js("""return [...document.querySelectorAll('.grafica')].filter(e => e.data && e.layout && e.layout.xaxis && e.layout.xaxis.tickvals)
                .map(e => ({ id: e.id, varias: e.data.length > 1 && e.layout.showlegend, orientacion: (e.layout.legend || {}).orientation,
                             etiquetas: e.layout.xaxis.tickvals.length, ancho: e._fullLayout._size.w,
                             desborde: document.documentElement.scrollWidth > document.documentElement.clientWidth,
                             cortadas: [...e.querySelectorAll('.legendtext')].filter(t => t.getBoundingClientRect().right > e.getBoundingClientRect().right + 1).length }));""")
            mal_leyenda = [i["id"] for i in info if i["varias"] and i["orientacion"] != "h"]
            cortadas = [f'{i["id"]}:{i["cortadas"]}' for i in info if i["cortadas"]]
            verificar(f"móvil · {pagina} · textos de la leyenda (con su total) completos", not cortadas, str(cortadas))
            mal_eje = [f'{i["id"]}:{i["etiquetas"]}' for i in info if i["etiquetas"] > max(2, i["ancho"] // 40)]
            verificar(f"móvil · {pagina} · leyendas debajo del gráfico", not mal_leyenda, str(mal_leyenda))
            verificar(f"móvil · {pagina} · etiquetas del eje sin superposición", not mal_eje, str(mal_eje))
            verificar(f"móvil · {pagina} · sin desplazamiento horizontal", not any(i["desborde"] for i in info))
            verificar(f"móvil · {pagina} · errores de consola", not q.errores(), str(q.errores()[:3]))
    finally:
        d.execute_cdp_cmd("Emulation.clearDeviceMetricsOverride", {})
        d.set_window_size(1400, 1000)


def probar_filtros_plegables(d, base):
    """Pantalla angosta: los filtros se pliegan tras el botón FILTROS (con el número de filtros activos); en escritorio no hay botón."""
    estado = """const t = document.querySelector('.filtros-toggle'), ms = [...document.querySelectorAll('.filtros .ms')];
        const visible = (e) => getComputedStyle(e).display !== 'none';
        return { toggle: visible(t), texto: t.textContent, expandido: t.getAttribute('aria-expanded'), ms: ms.filter(visible).length, total: ms.length,
                 buscador: visible(document.querySelector('.buscar')), conteo: visible(document.querySelector('.conteo-filtro')),
                 limpiar: visible(document.querySelector('.btn-limpiar')) };"""
    for pagina in ("index.html", "modificados.html"):
        d.set_window_size(1400, 1000)
        d.get("about:blank")
        q = Pagina(d, base, pagina)
        e = q.js(estado)
        verificar(f"filtros plegables · {pagina} · escritorio: sin botón y con todos los filtros", not e["toggle"] and e["ms"] == e["total"] and e["limpiar"], json.dumps(e))
        d.set_window_size(390, 900)
        try:
            time.sleep(0.4)
            e = q.js(estado)
            verificar(f"filtros plegables · {pagina} · móvil: plegados, con botón, buscador y conteo visibles",
                      e["toggle"] and e["ms"] == 0 and not e["limpiar"] and e["buscador"] and e["conteo"] and e["expandido"] == "false" and e["texto"] == "FILTROS", json.dumps(e))
            q.d.find_element(By.CSS_SELECTOR, ".filtros-toggle").click(); time.sleep(0.3)
            e = q.js(estado)
            verificar(f"filtros plegables · {pagina} · móvil: el botón despliega todos los filtros", e["ms"] == e["total"] and e["limpiar"] and e["expandido"] == "true", json.dumps(e))
            # Un filtro aplicado desde el panel desplegado: el botón informa 1 filtro activo y la página se actualiza
            sec = q.js("return [...document.querySelectorAll('.filtros .ms > .ms-btn')].findIndex(b => b.textContent.includes('SECTORES'))")
            antes = q.js("return document.querySelector('.conteo-filtro').textContent")
            q.d.find_elements(By.CSS_SELECTOR, ".filtros .ms > .ms-btn")[sec].click(); time.sleep(0.2)
            q.js("document.querySelector('.filtros .ms.abierto [data-todos]').click();")                      # desmarca TODOS
            op = q.d.find_element(By.CSS_SELECTOR, '.filtros .ms.abierto [data-op="PRIVADO"]')
            q.js("arguments[0].scrollIntoView({block: 'center'});", op)
            q.js("arguments[0].click();", op); q.esperar_listo()
            despues = q.js("return document.querySelector('.conteo-filtro').textContent")
            e = q.js(estado)
            verificar(f"filtros plegables · {pagina} · móvil: el botón muestra el número de filtros activos", e["texto"] == "FILTROS · 1" and despues != antes, f"{e['texto']!r} · {antes!r} → {despues!r}")
            q.d.find_element(By.CSS_SELECTOR, ".filtros-toggle").click(); time.sleep(0.2)        # plegar de nuevo
            e = q.js(estado)
            verificar(f"filtros plegables · {pagina} · móvil: al plegar conserva el filtro y el conteo", e["ms"] == 0 and e["conteo"] and e["texto"] == "FILTROS · 1", json.dumps(e))
            q.d.find_element(By.CSS_SELECTOR, ".filtros-toggle").click(); time.sleep(0.2)
            q.d.find_element(By.CSS_SELECTOR, ".filtros .btn-limpiar").click(); q.esperar_listo()
            verificar(f"filtros plegables · {pagina} · móvil: LIMPIAR FILTROS restablece el botón y el conteo",
                      q.js(estado)["texto"] == "FILTROS" and q.js("return document.querySelector('.conteo-filtro').textContent") == antes, q.js(estado)["texto"])
            verificar(f"filtros plegables · {pagina} · errores de consola", not q.errores(), str(q.errores()[:3]))
        finally:
            d.set_window_size(1400, 1000)


def probar_boton_otro_monitor(d, base):
    """El encabezado de cada página lleva un botón hacia el monitor del otro universo de programas: enlace absoluto, fuera del menú
    (los filtros no lo modifican), visible y con un tamaño táctil suficiente también en pantalla angosta."""
    destino = "https://dirplaneacionun.github.io/MONITOR-SNIES-POSGRADO/"
    for pagina in ("index.html", "nuevos.html", "modificados.html", "inactivos.html"):
        d.get(f"{base}/{pagina}#sector=PRIVADO"); time.sleep(2)
        info = d.execute_script("""const b = document.querySelectorAll('.encabezado .enc-cruce'), n = document.querySelector('.nav a[href^="nuevos.html"]');
            const r = b[0] ? b[0].getBoundingClientRect() : null;
            return { cuantos: b.length, href: b[0] && b[0].getAttribute('href'), texto: b[0] && b[0].textContent.trim(), etiqueta: b[0] && b[0].getAttribute('aria-label'),
                     dentroDelMenu: !!document.querySelector('.nav .enc-cruce'), destino: b[0] && b[0].target, menu: n && n.getAttribute('href'),
                     visible: !!r && r.width > 0 && r.height > 0 && r.right <= innerWidth };""")
        verificar(f"botón · {pagina} · un solo botón con el enlace del otro monitor", info["cuantos"] == 1 and info["href"] == destino, str(info))
        verificar(f"botón · {pagina} · texto y nombre accesible", (info["texto"] or "").startswith("IR A POSGRADO") and "Monitor SNIES Posgrado" in (info["etiqueta"] or ""), str(info))
        verificar(f"botón · {pagina} · fuera del menú, abre en la misma pestaña y visible", not info["dentroDelMenu"] and not info["destino"] and info["visible"], str(info))
        verificar(f"botón · {pagina} · los filtros cambian el menú pero no el botón", "sector=PRIVADO" in (info["menu"] or "") and info["href"] == destino, str(info))
        # Un clic navega a la dirección del botón (se intercepta para no salir del sitio de pruebas)
        ir = d.execute_script("""const b = document.querySelector('.enc-cruce'); let ir = null;
            b.addEventListener('click', (e) => { e.preventDefault(); ir = b.href; }, { once: true }); b.click(); return ir;""")
        verificar(f"botón · {pagina} · el clic lleva a la dirección del otro monitor", ir == destino, str(ir))
    d.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {"width": 390, "height": 900, "deviceScaleFactor": 2, "mobile": True})
    try:
        d.get(f"{base}/index.html"); time.sleep(2)
        m = d.execute_script("""const r = document.querySelector('.enc-cruce').getBoundingClientRect();
            return { ancho: Math.round(r.width), alto: Math.round(r.height), dentro: r.left >= 0 && r.right <= innerWidth, desborde: document.documentElement.scrollWidth > document.documentElement.clientWidth };""")
        verificar("botón · móvil · dentro de la pantalla, sin desplazamiento horizontal y con tamaño táctil", m["dentro"] and not m["desborde"] and m["alto"] >= 36 and m["ancho"] >= 150, str(m))
    finally:
        d.execute_cdp_cmd("Emulation.clearDeviceMetricsOverride", {})
        d.set_window_size(1400, 1000)


def probar_politica_de_contenido(d, base):
    """La política de seguridad está activa: bloquea scripts en línea y externos, y el Dashboard funciona sin violaciones."""
    for pagina in ("index.html", "modificados.html"):
        d.get("about:blank")
        Pagina(d, base, pagina)   # carga la página; su registro de consola se lee a continuación
        registro = d.get_log("browser")   # antes de provocar las violaciones de la prueba
        carga = [l["message"] for l in registro if "Content Security Policy" in l["message"]]
        errores = [l["message"] for l in registro if l["level"] == "SEVERE" and "favicon" not in l["message"]]
        res = d.execute_async_script("""const listo = arguments[arguments.length - 1]; let n = 0;
            document.addEventListener('securitypolicyviolation', () => n++);
            const a = document.createElement('script'); a.textContent = 'window.__csp = 1'; document.body.appendChild(a);
            const b = document.createElement('script'); b.src = 'https://example.com/x.js'; document.body.appendChild(b);
            setTimeout(() => listo({ violaciones: n, ejecuto: window.__csp === 1 }), 600);""")
        verificar(f"política de contenido · {pagina} · sin violaciones al cargar ni al usar el Dashboard", not carga and not errores, str((carga + errores)[:2]))
        verificar(f"política de contenido · {pagina} · bloquea un script en línea y uno externo", res == {"violaciones": 2, "ejecuto": False}, json.dumps(res))
        d.get_log("browser")   # descarta los registros de las violaciones provocadas, para que no pasen a la página siguiente


def tipografia_local():
    """El Dashboard no carga recursos de Google Fonts: la tipografía se sirve desde docs/assets/fuentes."""
    paginas = [(DOCS / f"{n}.html").read_text(encoding="utf-8") for n in ("index", "nuevos", "modificados", "inactivos")]
    css = (DOCS / "assets" / "estilos.css").read_text(encoding="utf-8")
    verificar("tipografía · sin Google Fonts", not any("googleapis" in t or "gstatic" in t for t in paginas + [css]))
    fuentes = [DOCS / "assets" / "fuentes" / n for n in ("montserrat-latin.woff2", "montserrat-latin-ext.woff2", "OFL.txt")]
    verificar("tipografía · archivos y licencia presentes", all(f.exists() for f in fuentes))
    verificar("tipografía · formato woff2", all(f.read_bytes()[:4] == b"wOF2" for f in fuentes[:2]))


_BASE = ["NOMBRE_INSTITUCION", "NOMBRE_DEL_PROGRAMA", "DEPARTAMENTO_OFERTA_PROGRAMA", "MUNICIPIO_OFERTA_PROGRAMA", "SECTOR", "MODALIDAD"]
_ACAD = ["NUMERO_CREDITOS", "NUMERO_PERIODOS_DE_DURACION", "PERIODICIDAD", "COSTO_MATRICULA_ESTUD_NUEVOS", "DIVISION_UNINORTE"]
COLUMNAS_INICIALES = {
    "nuevos": ["FECHA_DE_OBTENCION", "TIPO_NOVEDAD"] + _BASE + _ACAD,
    "modificados": ["FECHA_DE_OBTENCION", "CAMBIO_DETECTADO"] + _BASE + _ACAD,
    "inactivos": ["FECHA_DE_OBTENCION"] + _BASE + _ACAD,
}


def titulos_esperados(pagina):
    """Títulos de las gráficas y tablas de cada página, en el orden de presentación acordado."""
    if pagina == "index":
        return ["EVOLUCIÓN DE PROGRAMAS ACADÉMICOS ACTIVOS",
                "EVOLUCIÓN DE PROGRAMAS ACADÉMICOS NUEVOS, MODIFICADOS E INACTIVOS",
                "PROGRAMAS ACADÉMICOS ACTIVOS POR SECTOR",
                "EVOLUCIÓN DE PROGRAMAS ACADÉMICOS ACTIVOS POR SECTOR",
                "DEPARTAMENTOS CON MAYOR NÚMERO DE PROGRAMAS ACADÉMICOS ACTIVOS",
                "UNIVERSIDADES CON MAYOR NÚMERO DE PROGRAMAS ACADÉMICOS ACTIVOS",
                "EVOLUCIÓN DE PROGRAMAS ACADÉMICOS ACTIVOS POR MODALIDAD",
                "PROGRAMAS ACADÉMICOS ACTIVOS POR NÚMERO DE PERIODOS DE DURACIÓN",
                "EVOLUCIÓN DE PROGRAMAS ACADÉMICOS ACTIVOS POR CAMPO DE CINE ESPECÍFICO",
                "EVOLUCIÓN DE PROGRAMAS ACADÉMICOS ACTIVOS POR DIVISIÓN DE UNINORTE",
                "REGISTROS DE PROGRAMAS ACADÉMICOS NUEVOS, MODIFICADOS E INACTIVOS"]
    N = pagina.upper()
    t = [f"EVOLUCIÓN DE PROGRAMAS ACADÉMICOS {N}"]
    if pagina == "modificados":
        t.append("EVOLUCIÓN DE PROGRAMAS ACADÉMICOS MODIFICADOS POR TIPO DE CAMBIO")
    t += [f"PROGRAMAS ACADÉMICOS {N} POR SECTOR", f"EVOLUCIÓN DE PROGRAMAS ACADÉMICOS {N} POR SECTOR",
          f"DEPARTAMENTOS CON MAYOR NÚMERO DE PROGRAMAS ACADÉMICOS {N}", f"UNIVERSIDADES CON MAYOR NÚMERO DE PROGRAMAS ACADÉMICOS {N}",
          f"EVOLUCIÓN DE PROGRAMAS ACADÉMICOS {N} POR MODALIDAD", f"PROGRAMAS ACADÉMICOS {N} POR NÚMERO DE PERIODOS DE DURACIÓN",
          f"EVOLUCIÓN DE PROGRAMAS ACADÉMICOS {N} POR CAMPO DE CINE ESPECÍFICO", f"EVOLUCIÓN DE PROGRAMAS ACADÉMICOS {N} POR DIVISIÓN DE UNINORTE"]
    if pagina == "modificados":
        t += ["TRANSICIONES DE MODALIDAD: ANTERIOR → NUEVA", "AUMENTOS Y REDUCCIONES DE NÚMERO DE CRÉDITOS EN PROGRAMAS ACADÉMICOS",
              "AUMENTOS Y REDUCCIONES DE NÚMERO DE PERIODOS DE DURACIÓN EN PROGRAMAS ACADÉMICOS",
              "REDUCCIONES DE COSTO DE MATRÍCULA EN PROGRAMAS ACADÉMICOS", "AUMENTOS DE COSTO DE MATRÍCULA EN PROGRAMAS ACADÉMICOS"]
    t.append(f"REGISTROS DE PROGRAMAS ACADÉMICOS {N}")
    return t


NEGRO, VERDE, AMARILLO, OCRE, ROJO = "#151515", "#1E8E5A", "#FFCC00", "#B78B1E", "#960A11"


def probar_estructura(d, base):
    """Títulos y orden de las tarjetas, subtítulo, buscador, botón DESCARGAR (Excel), columnas de las tablas, colores y gráficas retiradas."""
    for pagina in ("index", "nuevos", "modificados", "inactivos"):
        d.get("about:blank")
        q = Pagina(d, base, f"{pagina}.html")
        info = q.js("""const g = (id) => document.getElementById(id);
            return { titulos: [...document.querySelectorAll('.tarjeta-tit')].map(t => t.textContent),
              sub: (document.querySelector('.enc-sub') || {}).textContent, buscador: document.querySelector('.buscar').placeholder,
              descargas: [...document.querySelectorAll('[data-descargar]')].map(b => b.textContent.trim()),
              texto: document.body.innerText, ids: [...document.querySelectorAll('.grafica')].map(e => e.id),
              logos: [...document.querySelectorAll('img')].map(i => [i.className, i.alt, i.complete && i.naturalWidth > 0, i.getAttribute('src'), Math.round(i.getBoundingClientRect().height)]) };""")
        verificar(f"estructura · {pagina} · títulos y orden de las tarjetas", info["titulos"] == titulos_esperados(pagina),
                  str([t for t in info["titulos"] if t not in titulos_esperados(pagina)][:3]) + str([t for t in titulos_esperados(pagina) if t not in info["titulos"]][:3]))
        verificar(f"estructura · {pagina} · subtítulo bajo el título principal", info["sub"] == "Programas Académicos Universitarios de Pregrado en Colombia", str(info["sub"]))
        verificar(f"estructura · {pagina} · texto del buscador", info["buscador"] == BUSCADOR, info["buscador"])
        verificar(f"estructura · {pagina} · botón DESCARGAR", bool(info["descargas"]) and all(t == "DESCARGAR" for t in info["descargas"]) and "PARQUET" not in info["texto"].upper() and "XLSX" not in info["texto"].upper(), str(info["descargas"]))
        verificar(f"estructura · {pagina} · sin 'Variación promedio' ni gráficas retiradas",
                  "Variación promedio" not in info["texto"] and not {"g-antiguedad", "g-balance"} & set(info["ids"]) and "ANTIGÜEDAD" not in info["texto"].upper()
                  and "BALANCE NETO" not in info["texto"].upper(), "")
        if pagina != "index":
            cols = q.js("return [...document.querySelectorAll('#tabla th')].map(t => t.dataset.c)")
            esperadas = COLUMNAS_INICIALES[pagina]
            verificar(f"estructura · {pagina} · orden de columnas de la tabla", cols[:len(esperadas)] == esperadas and "REACTIVADO_POSTERIORMENTE" not in cols, str(cols[:14]))
            fuente = [c for c in pd.read_parquet(ROOT / "Novedades" / f"{pagina.capitalize()}.parquet").columns if c not in esperadas]
            verificar(f"estructura · {pagina} · las demás columnas conservan el orden del archivo", cols[len(esperadas):] == fuente, str(cols[len(esperadas):][:3]))
        logos = {l[0]: l for l in info["logos"]}
        verificar(f"marca · {pagina} · logotipo blanco en el encabezado y principal en el pie, con texto alternativo y carga correcta",
                  set(logos) == {"enc-logo", "pie-logo"} and all(l[1] == "Universidad del Norte" and l[2] for l in logos.values())
                  and logos["enc-logo"][3].endswith("logo-uninorte-direccion-blanco.png") and logos["pie-logo"][3].endswith("logo-uninorte-direccion-principal.png"), str(info["logos"]))
        icono = q.js("const l = document.querySelector('link[rel=icon]'); return l ? l.getAttribute('href') : null")
        estado = q.js("const l = document.querySelector('link[rel=icon]'); const x = new XMLHttpRequest(); x.open('GET', l.href, false); x.send(); return [x.status, x.responseText.length]") if icono else None
        verificar(f"marca · {pagina} · favicon institucional enlazado y disponible", icono == "assets/img/favicon-uninorte.ico" and estado and estado[0] == 200, f"{icono} {estado}")
        verificar(f"marca · {pagina} · el logotipo del encabezado no altera la altura del encabezado", logos["enc-logo"][4] == 52, str(logos["enc-logo"]))
        verificar(f"estructura · {pagina} · errores de consola", not q.errores(), str(q.errores()[:3]))

    # Colores por apartado
    def colores(pagina, js):
        d.get("about:blank")
        q = Pagina(d, base, f"{pagina}.html")
        return q.js(js)
    g = "const g = (id) => document.getElementById(id).data;"
    c = colores("index", g + "return { activos: g('g-activos')[0].line.color, deptos: g('g-deptos')[0].marker.color, periodos: g('g-periodos')[0].marker.color, sector: g('g-sector')[0].marker.colors, sectorEvol: g('g-sector-evol').map(t => t.line.color) };")
    verificar("colores · inicio · activos, departamentos y periodos en negro", c["activos"] == c["deptos"] == c["periodos"] == NEGRO, str(c))
    verificar("colores · inicio · sector en rojo y negro", set(c["sector"]) == {ROJO, NEGRO} and set(c["sectorEvol"]) == {ROJO, NEGRO}, str(c))
    for pagina, color in (("nuevos", VERDE), ("modificados", AMARILLO)):
        c = colores(pagina, g + "return { sector: g('g-sector')[0].marker.colors, sectorEvol: g('g-sector-evol').map(t => t.line.color), univ: g('g-instituciones')[0].marker.color, deptos: g('g-deptos')[0].marker.color };")
        linea = OCRE if color == AMARILLO else color   # en líneas, Modificados usa el ocre (el amarillo casi no se ve sobre blanco)
        verificar(f"colores · {pagina} · sector y universidades en {color}", set(c["sector"]) == {color, NEGRO} and set(c["sectorEvol"]) == {linea, NEGRO} and c["univ"] == color == c["deptos"], str(c))
    c = colores("modificados", g + "return { evol: g('g-evolucion').map(t => t.line.color), tipos: g('g-tipos').map(t => t.line.color) };")
    verificar("colores · modificados · la línea de evolución usa ocre, no amarillo", c["evol"] == [OCRE] and AMARILLO not in c["tipos"] and OCRE not in c["tipos"], str(c))
    c = colores("modificados", g + "return { h: g('g-deptos')[0].marker.line, v: g('g-periodos')[0].marker.line, pie: g('g-sector')[0].marker.line.color, red: g('g-creditos')[1].marker.line };")
    verificar("colores · modificados · las barras y el sector amarillos llevan contorno ocre", c["h"] == {"color": OCRE, "width": 1} == c["v"] == c["red"]
              and sorted(c["pie"]) == sorted([OCRE, "#FFFFFF"]), str(c))
    c = colores("nuevos", g + "return { h: g('g-deptos')[0].marker.line.width, v: g('g-periodos')[0].marker.line.width };")
    verificar("colores · nuevos · las barras de otros colores no llevan contorno", c["h"] == 0 == c["v"], str(c))
    c = colores("index", g + "return g('g-novedades').map(t => t.line.color);")
    verificar("colores · inicio · novedades: verde, ocre y rojo", sorted(c) == sorted([VERDE, OCRE, ROJO]), str(c))   # la leyenda se ordena por total
    c = colores("modificados", g + "return { cred: g('g-creditos').map(t => t.marker.color), per: g('g-periodos-dir').map(t => t.marker.color), heat: g('g-transiciones')[0].colorscale };")
    verificar("colores · modificados · reducciones y transiciones en amarillo, aumentos en negro",
              c["cred"] == [NEGRO, AMARILLO] and c["per"] == [NEGRO, AMARILLO] and c["heat"][-1][1] == AMARILLO, str(c))
    c = colores("inactivos", g + "return { sector: g('g-sector')[0].marker.colors, univ: g('g-instituciones')[0].marker.color };")
    verificar("colores · inactivos · sector y universidades en rojo", set(c["sector"]) == {ROJO, NEGRO} and c["univ"] == ROJO, str(c))

    # La barra de filtros permanece visible al desplazarse (pantallas de más de 640 px): se mide su posición real
    for pagina in ("index", "modificados"):
        d.get("about:blank")
        q = Pagina(d, base, f"{pagina}.html")
        tope = q.js("window.scrollTo(0, 2500); return new Promise(r => setTimeout(() => r(Math.round(document.querySelector('.filtros').getBoundingClientRect().top)), 300));")
        verificar(f"barra de filtros · {pagina} · permanece visible al desplazarse", tope == 0, f"posición superior {tope} px tras desplazar 2.500 px")

    # Posición de las gráficas: el tipo de cambio a la derecha de la evolución de modificados
    d.get("about:blank")
    q = Pagina(d, base, "modificados.html")
    r = q.js("const a = document.getElementById('g-evolucion').getBoundingClientRect(), b = document.getElementById('g-tipos').getBoundingClientRect(); return { aX: a.x, bX: b.x, aY: a.y, bY: b.y };")
    verificar("estructura · modificados · el tipo de cambio queda a la derecha de la evolución", r["bX"] > r["aX"] and abs(r["aY"] - r["bY"]) < 2, str(r))


def probar_alturas(d, base):
    """El encabezado (último dato o total) y las tarjetas de indicadores tienen la misma altura en todas las páginas."""
    alturas = {}
    for pagina in ("index", "nuevos", "modificados", "inactivos"):
        d.get("about:blank")
        q = Pagina(d, base, f"{pagina}.html")
        alturas[pagina] = q.js("""const h = (s) => { const e = document.querySelector(s); return e ? Math.round(e.getBoundingClientRect().height * 10) / 10 : null; };
            return { encabezado: h('.encabezado'), total: h('.enc-total'), kpis: [...document.querySelectorAll('.kpi')].map(k => Math.round(k.getBoundingClientRect().height)) };""")
    verificar("alturas · encabezado y cuadro de total iguales en todas las páginas",
              len({(a["encabezado"], a["total"]) for a in alturas.values()}) == 1, str({k: (v["encabezado"], v["total"]) for k, v in alturas.items()}))
    verificar("alturas · tarjetas de indicadores de Inicio con la misma altura", len(set(alturas["index"]["kpis"])) == 1 and len(alturas["index"]["kpis"]) == 4, str(alturas["index"]["kpis"]))


def probar_tablas_inicio(p):
    """Tablas de novedades de Inicio: pestañas (Nuevos por defecto), una visible a la vez y filtros que afectan siempre las tres."""
    info = p.js("""return { pestanas: [...document.querySelectorAll('[data-tab]')].map(b => [b.dataset.tab, b.getAttribute('aria-selected')]),
        visibles: [...document.querySelectorAll('[role=tabpanel]')].filter(e => !e.hidden).map(e => e.id) };""")
    verificar("inicio · pestañas de novedades: Nuevos por defecto y una sola tabla visible",
              info["pestanas"] == [["nuevos", "true"], ["modificados", "false"], ["inactivos", "false"]] and info["visibles"] == ["panel-nuevos"], str(info))
    cols = {t: p.js("return [...document.querySelectorAll(`#tabla-${arguments[0]} th`)].map(t => t.dataset.c)", t) for t in NOV}
    verificar("inicio · columnas de las tres tablas en el orden acordado", all(cols[t][:len(COLUMNAS_INICIALES[t])] == COLUMNAS_INICIALES[t] for t in NOV), str({t: c[:8] for t, c in cols.items()}))
    # Un filtro cambia las tres tablas aunque solo una esté visible
    aislar(p, 0, "mayor", "g")
    esperado = {t: len(filtrar(NOV[t], {"universidades": ("grupo", catalogos.GRUPO_MAYOR_INTERES)}, None, CAMPOS_BUSQUEDA)) for t in NOV}
    estado = p.estado()
    verificar("inicio · los filtros afectan las tres tablas aunque no estén visibles", estado["tablas"] == estado["tabs"] == esperado, f"{estado['tablas']} vs {esperado}")
    # Cambiar de pestaña muestra la tabla filtrada
    for t in ("modificados", "inactivos", "nuevos"):
        p.d.find_element(By.CSS_SELECTOR, f'[data-tab="{t}"]').click(); time.sleep(0.2)
        vis = p.js("return [...document.querySelectorAll('[role=tabpanel]')].filter(e => !e.hidden).map(e => e.id)")
        filas = p.js("return Number(document.querySelector(`#tabla-${arguments[0]} [data-n]`).textContent.replace(/\\D/g, ''))", t)
        verificar(f"inicio · pestaña {t}: solo su tabla visible y con los registros filtrados", vis == [f"panel-{t}"] and filas == esperado[t], f"{vis} · {filas} vs {esperado[t]}")
    reset_filtros(p)
    # Exportación de la tabla visible con los filtros aplicados: solo sus registros
    aislar(p, 0, "mayor", "g")
    p.cerrar()
    verificar_xlsx("inicio · tabla de nuevos", exportar_xlsx(p, "#tabla-nuevos [data-descargar]"),
                   filtrar(NOV["nuevos"], {"universidades": ("grupo", catalogos.GRUPO_MAYOR_INTERES)}, None, CAMPOS_BUSQUEDA))
    reset_filtros(p)


def probar_titulos_pestana(d, base):
    """El título de la pestaña del navegador es el del apartado activo y cambia solo al navegar entre apartados."""
    esperado = {"index": "PROGRAMAS ACADÉMICOS ACTIVOS", "nuevos": "PROGRAMAS ACADÉMICOS NUEVOS",
                "modificados": "PROGRAMAS ACADÉMICOS MODIFICADOS", "inactivos": "PROGRAMAS ACADÉMICOS INACTIVOS"}
    d.get("about:blank")
    q = Pagina(d, base, "index.html")
    for pagina in ("index", "nuevos", "modificados", "inactivos", "index"):
        if d.execute_script("return location.pathname.split('/').pop()") != f"{pagina}.html":
            d.find_element(By.CSS_SELECTOR, f'.nav a[href^="{pagina}.html"]').click()   # navegación real desde el menú
            q.esperar_listo()
        verificar(f"título de pestaña · {pagina}", d.title == esperado[pagina], d.title)
    verificar("título de pestaña · el apartado activo del menú coincide con el título",
              d.execute_script("return document.querySelector('.nav a.activa').textContent") == "INICIO")


def probar_rango_temporal(d, base):
    """Cada gráfica temporal empieza en la primera ejecución con datos de su métrica, no en la primera ejecución global."""
    def valido(df, tipo):
        """Primera ejecución con un cambio numérico válido (anterior y nuevo) de ese tipo en alguno de los registros."""
        fechas = [f for f, cb in zip(df["FECHA_DE_OBTENCION"], df["_CB"]) if par_numerico(cb.get(tipo))]
        return min(fechas) if fechas else None
    primera_global = C["fechas_ejecucion"][0]
    x0 = lambda q, gid: q.js("const g = document.getElementById(arguments[0]); return g && g.data && g.data[0] ? String(g.data[0].x[0]).slice(0, 10) : null", gid)  # noqa: E731
    for tipo in NOV:
        d.get("about:blank")
        q = Pagina(d, base, f"{tipo}.html")
        inicio = NOV[tipo]["FECHA_DE_OBTENCION"].min()
        graficas = ["g-evolucion", "g-sector-evol", "g-division", "g-modalidad", "g-cine"] + (["g-tipos"] if tipo == "modificados" else [])
        valores = {g: x0(q, g) for g in graficas}
        verificar(f"rango temporal · {tipo} · las gráficas empiezan en la primera fecha con registros ({inicio})",
                  all(v == inicio for v in valores.values()) and inicio > primera_global, str(valores))
        if tipo == "modificados":
            for gid, cambio in (("g-creditos", "NUMERO DE CREDITOS"), ("g-periodos-dir", "NUMERO DE PERIODOS")):
                esperado = valido(NOV[tipo], cambio)
                verificar(f"rango temporal · modificados · {gid} empieza en el primer cambio válido ({esperado})", x0(q, gid) == esperado, f"{x0(q, gid)} vs {esperado}")
            verificar("rango temporal · modificados · número de periodos empieza después que créditos", valido(NOV[tipo], "NUMERO DE PERIODOS") > valido(NOV[tipo], "NUMERO DE CREDITOS"), "")
        # Un periodo anterior al inicio de la métrica no dibuja gráficas temporales; uno que lo cruza empieza en el inicio
        d.get("about:blank")
        q = Pagina(d, base, f"{tipo}.html#fecha={primera_global}")
        # Una fecha sin datos para esta página no es seleccionable: la dirección incompatible se descarta y se muestran todas las fechas
        verificar(f"rango temporal · {tipo} · una fecha anterior a los datos no se aplica ni deja periodos sin información",
                  x0(q, "g-evolucion") == inicio and etiqueta_fechas(q) == "TODAS LAS FECHAS", f"{x0(q, 'g-evolucion')} · {etiqueta_fechas(q)}")
        d.get("about:blank")
        q = Pagina(d, base, f"{tipo}.html#desde={primera_global}&hasta={inicio}")
        verificar(f"rango temporal · {tipo} · un rango que cruza el inicio empieza en {inicio}", x0(q, "g-evolucion") == inicio, str(x0(q, "g-evolucion")))
        verificar(f"rango temporal · {tipo} · errores de consola", not q.errores(), str(q.errores()[:3]))
    d.get("about:blank")
    q = Pagina(d, base, "index.html")
    inicio = min(NOV[t]["FECHA_DE_OBTENCION"].min() for t in NOV)
    verificar(f"rango temporal · inicio · novedades desde {inicio} y activos desde la primera ejecución con activos",
              x0(q, "g-novedades") == inicio and all(x0(q, g) == C["fechas_activos"][0] for g in ("g-activos", "g-modalidad", "g-division", "g-cine", "g-sector-evol")),
              f"{x0(q, 'g-novedades')} · {x0(q, 'g-activos')}")
    # Nuevas ejecuciones semanales: el inicio se calcula de los datos, no está escrito en el código
    r = q.js("""const A = window.App; const regs = [{ FECHA_DE_OBTENCION: '2027-01-05' }, { FECHA_DE_OBTENCION: '2026-12-29' }];
        const lista = ['2026-12-22', '2026-12-29', '2027-01-05', '2027-01-12'];
        return { inicio: A.primeraFecha(regs), desde: A.desdeFecha(lista, A.primeraFecha(regs)), sinDatos: A.desdeFecha(lista, A.primeraFecha([])) };""")
    verificar("rango temporal · el inicio sale de los datos (nuevas ejecuciones semanales)",
              r == {"inicio": "2026-12-29", "desde": ["2026-12-29", "2027-01-05", "2027-01-12"], "sinDatos": []}, str(r))


def probar_unidades_y_etiquetas(d, base):
    """Una sola unidad de medida ("registros"), opciones de datos sin tildes (HIBRIDA, SIN INFORMACION), cambios en Modificados y un solo término para la ejecución."""
    for pagina in ("index", "nuevos", "modificados", "inactivos"):
        d.get("about:blank")
        q = Pagina(d, base, f"{pagina}.html")
        info = q.js("""const t = (s) => (document.querySelector(s) || {}).textContent || '';
            const plantillas = [...document.querySelectorAll('.grafica')].flatMap(e => (e.data || []).map(tr => tr.hovertemplate || '').filter(Boolean));
            const modal = (document.getElementById('g-modalidad').data || []).map(tr => tr.name.split(' · ')[0]);
            const ms = [...document.querySelectorAll('.filtros .ms')].find(m => m.querySelector('.ms-btn').textContent.includes('MODALIDADES'));
            return { conteo: t('.conteo-filtro'), total: t('#total-s'), plantillas, modal, texto: document.body.innerText,
                     opcionesMod: [...ms.querySelectorAll('.ms-ops .ms-op')].map(l => [l.querySelector('input').dataset.op, l.textContent.trim()]),
                     encabezado: t('.enc-total'), ejes: [...document.querySelectorAll('.grafica')].map(e => e.layout && e.layout.yaxis && e.layout.yaxis.title ? e.layout.yaxis.title.text : '').filter(Boolean) };""")
        verificar(f"unidades · {pagina} · conteo de filtros en registros", info["conteo"].split(" ", 1)[1].startswith("registro"), info["conteo"])
        if pagina != "index":
            verificar(f"unidades · {pagina} · total del encabezado en registros", info["total"] in ("registros", "registro"), info["total"])
        verificar(f"unidades · {pagina} · ninguna gráfica usa programas, cambios ni acumulado como unidad",
                  all(("registros" in h or "%{" not in h) and "programas</" not in h and "cambios<" not in h for h in info["plantillas"]), str([h for h in info["plantillas"] if "registros" not in h][:2]))
        verificar(f"unidades · {pagina} · ejes en registros", all(e in ("REGISTROS", "MODALIDAD ANTERIOR") for e in info["ejes"]), str(info["ejes"]))
        # Todas las gráficas de líneas y de barras rotulan su eje de conteo con la misma unidad (REGISTROS)
        sin_titulo = q.js("""return [...document.querySelectorAll('.grafica')].filter(e => e.data && e.data.length && ['scatter', 'bar'].includes(e.data[0].type)).filter(e => {
            const eje = e.data[0].orientation === 'h' ? e.layout.xaxis : e.layout.yaxis;
            return !(eje && eje.title && eje.title.text === 'REGISTROS'); }).map(e => e.id);""")
        verificar(f"unidades · {pagina} · todas las gráficas de líneas y barras rotulan su eje de conteo como REGISTROS", not sin_titulo, str(sin_titulo))
        hibrida = [o for o in info["opcionesMod"] if o[0] == "HIBRIDA"]
        verificar(f"etiquetas de agrupaciones · {pagina} · HIBRIDA sin tilde en el filtro de modalidades y en la leyenda",
                  hibrida == [["HIBRIDA", "HIBRIDA"]] and "HIBRIDA" in info["modal"] and "HÍBRIDA" not in info["texto"], f"{hibrida} · {info['modal']}")
        verificar(f"ejecución · {pagina} · sin 'Descarga más reciente' ni 'Sin descargas'", "Descarga más reciente" not in info["texto"] and "Sin descargas" not in info["texto"], "")
    d.get("about:blank")
    q = Pagina(d, base, "modificados.html")
    ejes = q.js("const g = document.getElementById('g-transiciones'); return [g.data[0].x, g.data[0].y]")
    verificar("etiquetas de agrupaciones · modificados · transiciones de modalidad sin tildes", "HÍBRIDA" not in ejes[0] + ejes[1] and set(ejes[0]) == set(ejes[1]) <= set(C["catalogos"]["grupos_modalidad"]), str(ejes))
    ayuda = q.js("return document.getElementById('t-g-creditos').parentElement.querySelector('.tarjeta-sub').textContent")
    verificar("colores · modificados · la descripción menciona barras amarillas", "barras amarillas" in ayuda and "naranja" not in ayuda, ayuda)
    mod = NOV["modificados"]
    miles = lambda n: f"{n:,}".replace(",", ".")  # noqa: E731
    conteo = q.js("return document.querySelector('.conteo-filtro').textContent")
    verificar("registros · modificados · el contador de filtros informa solo registros (un registro por programa y ejecución)",
              conteo == f"{miles(len(mod))} registros", conteo)
    d.get("about:blank")
    q2 = Pagina(d, base, "index.html")
    f = C["ultima_ejecucion"]
    esperado = f"Ejecución del {f[8:10]}/{f[5:7]}/{f[:4]}"
    subs = q2.js("return Object.fromEntries(['nuevos', 'modificados', 'inactivos'].map(k => [k, (document.querySelector('.kpi.k-' + k + ' .kpi-s') || {}).textContent]));")
    verificar("tarjetas · inicio · nuevos, modificados e inactivos muestran 'Ejecución del DD/MM/AAAA' con la fecha de la última ejecución",
              all(v == esperado for v in subs.values()), f"{subs} vs {esperado!r}")
    verificar("tarjetas · inicio · la tarjeta de modificados usa el mismo marcador de fecha que las demás y no tiene subtítulo propio",
              q2.js("return document.querySelectorAll('.kpi .kpi-s [data-fecha-ultima]').length") == 3 and q2.js("return !document.getElementById('k-modificados-s')"), "")
    verificar("etiquetas de agrupaciones · catálogo de modalidades agrupadas con SIN INFORMACION", "SIN INFORMACION" in C["catalogos"]["grupos_modalidad"], str(C["catalogos"]["grupos_modalidad"]))


PALETA_SERIES = ["#960A11", "#151515", "#8C6A12", "#2A6F97", "#D17367", "#606311", "#148A87", "#66516C", "#B6702D", "#404971", "#4F8F5B", "#B5618D", "#81764B", "#5A1620", "#6E6E6E"]
GRIS_OTROS = "#9E9E9E"


def probar_sectores_nuevos(d, base):
    """Un sector que el SNIES incorpore (no previsto) se dibuja con un color de la paleta, distinto del acento y del negro, igual en el anillo y la evolución."""
    d.get("about:blank")
    q = Pagina(d, base, "nuevos.html")
    r = q.js("""const A = window.App, s = ['OFICIAL', 'PRIVADO', 'MIXTO', 'OTRO SECTOR'];
        return { orden: A.ordenSectores(['MIXTO', 'OFICIAL', 'PRIVADO', 'OTRO SECTOR']), colores: A.coloresSector(s), conAcento: A.coloresSector(s, '#1E8E5A'), sinNuevos: A.coloresSector(['OFICIAL', 'PRIVADO']) };""")
    nuevos = [r["colores"]["MIXTO"], r["colores"]["OTRO SECTOR"]]
    verificar("sectores nuevos · orden: privado y oficial primero y los demás alfabéticos", r["orden"] == ["PRIVADO", "OFICIAL", "MIXTO", "OTRO SECTOR"], str(r["orden"]))
    verificar("sectores nuevos · cada uno con un color propio de la paleta, distinto del rojo, del negro y del gris",
              len(set(nuevos)) == 2 and all(c in PALETA_SERIES and c not in ("#960A11", "#151515") for c in nuevos), str(nuevos))
    verificar("sectores nuevos · privado y oficial conservan su regla (acento y negro) con o sin sectores nuevos",
              r["colores"]["PRIVADO"] == "#960A11" and r["colores"]["OFICIAL"] == "#151515" and r["conAcento"]["PRIVADO"] == "#1E8E5A"
              and r["sinNuevos"] == {"OFICIAL": "#151515", "PRIVADO": "#960A11"} and "#1E8E5A" not in (r["conAcento"]["MIXTO"], r["conAcento"]["OTRO SECTOR"]), str(r))
    verificar("sectores nuevos · errores de consola", not q.errores(), str(q.errores()[:3]))


def probar_colores_series(d, base):
    """Gráficas de líneas de varias series: colores de la paleta institucional, sin repetirse en una gráfica y estables entre páginas."""
    por_pagina = {}
    for pagina in ("index", "nuevos", "modificados", "inactivos"):
        d.get("about:blank")
        q = Pagina(d, base, f"{pagina}.html")
        por_pagina[pagina] = q.js("""const out = {};
            for (const id of ['g-modalidad', 'g-division', 'g-cine', 'g-tipos']) {
              const e = document.getElementById(id); if (e && e.data) out[id] = e.data.map(t => [t.name.split(' · ')[0], t.line.color, t.line.dash, t.line.width]);
            }
            return out;""")
        for gid, series in por_pagina[pagina].items():
            colores = [s[1] for s in series]
            verificar(f"colores de series · {pagina} · {gid} · solo colores de la paleta, sin repetir ninguno",
                      all(c in PALETA_SERIES + [GRIS_OTROS] for c in colores) and len(set(colores)) == len(colores), str(colores))
            verificar(f"colores de series · {pagina} · {gid} · líneas continuas del mismo grosor", {(s[2], s[3]) for s in series} == {("solid", 2)}, str({(s[2], s[3]) for s in series}))
        verificar(f"colores de series · {pagina} · errores de consola", not q.errores(), str(q.errores()[:3]))
    # Una misma división conserva su color en todas las páginas, y un mismo campo de CINE casi siempre (cambia solo si choca con otro mostrado)
    for gid, minimo in (("g-division", 1.0), ("g-cine", 0.8)):
        mapas = [{s[0]: s[1] for s in por_pagina[p].get(gid, [])} for p in por_pagina]
        comunes = [(n, [m[n] for m in mapas if n in m]) for n in {n for m in mapas for n in m}]
        iguales = [n for n, cs in comunes if len(set(cs)) == 1]
        verificar(f"colores de series · {gid} · el mismo elemento conserva su color entre páginas", len(iguales) >= minimo * len(comunes),
                  f"{len(iguales)} de {len(comunes)} · distintos: {[n for n, cs in comunes if len(set(cs)) > 1][:3]}")


def probar_interfaz_filtros(d, base):
    """
    Sin botón AISLAR ni aviso de última opción; sin filtro de municipios; las búsquedas de los desplegables (universidades,
    programas, departamentos, campos específicos y la de la gráfica de CINE) miden 22 px; las tablas inferiores tienen un alto máximo de 540 px.
    """
    for pagina in ("index", "nuevos", "modificados", "inactivos"):
        d.get("about:blank")
        q = Pagina(d, base, f"{pagina}.html")
        info = q.js("""const html = document.documentElement.outerHTML;
            const ms = [...document.querySelectorAll('.filtros .ms:not(.fs)')];
            return { aislar: document.querySelectorAll('.ms-aislar, [data-aislar], [data-aislar-g], .ms-aviso').length, restos: /AISLAR|Aislar|data-solo|ms-solo/.test(html),
                     municipios: ms.some(m => /MUNICIPIO/i.test(m.querySelector('.ms-btn').textContent)), conBusqueda: ms.map((m, i) => m.querySelector('input[type=search]') ? i : -1).filter(i => i >= 0),
                     envolturas: [...document.querySelectorAll('.tabla-env')].map(e => getComputedStyle(e).maxHeight) };""")
        verificar(f"filtros · {pagina} · sin botón AISLAR ni aviso de última opción", info["aislar"] == 0 and not info["restos"], json.dumps(info))
        verificar(f"filtros · {pagina} · sin filtro de municipios", not info["municipios"] and "municipio=" not in d.current_url, json.dumps(info))
        verificar(f"filtros · {pagina} · tablas inferiores con alto máximo de 540 px", bool(info["envolturas"]) and set(info["envolturas"]) == {"540px"}, str(info["envolturas"]))
        alturas = {}
        for i in info["conBusqueda"]:
            q.abrir(i)
            alturas[i] = q.js("return Math.round(document.querySelector('.filtros .ms.abierto input[type=search]').getBoundingClientRect().height * 10) / 10")
        q.cerrar()
        verificar(f"filtros · {pagina} · las {len(alturas)} búsquedas de los desplegables miden 22 px", len(alturas) >= 4 and set(alturas.values()) == {22}, str(alturas))
        if q.js("return !!document.querySelector('#cine-ctrl .ms-btn')"):
            q.d.find_element(By.CSS_SELECTOR, "#cine-ctrl .ms-btn").click()
            alto = q.js("return Math.round(document.querySelector('#cine-ctrl input[type=search]').getBoundingClientRect().height * 10) / 10")
            q.cerrar()
            verificar(f"filtros · {pagina} · la búsqueda del desplegable de la gráfica de CINE mide 22 px", alto == 22, str(alto))
        # Textos descriptivos (descripciones de las tarjetas, pie, indicadores y descripciones de los botones) sin palabras en mayúsculas sostenidas
        # (se admiten las siglas CINE y SNIES)
        mayusculas = q.js("""const permitidas = new Set(['CINE', 'SNIES']), re = /\b[A-ZÁÉÍÓÚÑÜ]{3,}\b/g;
            const textos = [...document.querySelectorAll('.tarjeta-sub, .pie-pagina, .kpi-s')].map(e => e.textContent)
                .concat([...document.querySelectorAll('.fs-quitar, .buscar-btn, .filtros-toggle')].map(e => (e.getAttribute('title') || '') + ' ' + (e.getAttribute('aria-label') || '')));
            return textos.flatMap(t => (t.match(re) || []).filter(w => !permitidas.has(w)));""")
        verificar(f"textos · {pagina} · los textos descriptivos no usan palabras en mayúsculas sostenidas (salvo CINE y SNIES)", not mayusculas, str(sorted(set(mayusculas))[:5]))
        verificar(f"filtros · {pagina} · errores de consola", not q.errores(), str(q.errores()[:3]))


def probar_histogramas_costo(d, base):
    """
    Histogramas de aumentos y reducciones del costo de matrícula (Modificados): ubicación bajo las gráficas de créditos y de
    periodos, títulos, color amarillo con contorno ocre, conteo sobre cada barra, rangos, tooltip con registros y porcentaje del
    total (también con el cursor real) y coherencia de los porcentajes. Los conteos por rango se verifican en comparar_detalle.
    """
    d.get("about:blank")
    q = Pagina(d, base, "modificados.html")
    info = q.js("""const tr = (id) => { const e = document.getElementById(id); return e && e.data ? e.data[0] : null; };
        const orden = [...document.querySelectorAll('section.tarjeta')].map(s => s.querySelector('.tarjeta-tit').id);
        const texto = (id) => document.getElementById(id).textContent.trim();
        const sub = (id) => document.getElementById(id).parentElement.querySelector('.tarjeta-sub').textContent;
        const hover = (id, i) => { const e = document.getElementById(id); Plotly.Fx.hover(e, [{ curveNumber: 0, pointNumber: i }]);
            const h = e.querySelector('.hovertext'); return h ? h.textContent : null; };
        const grafica = (id) => { const t = tr(id); const e = document.getElementById(id);
            return t && { type: t.type, x: t.x, y: Array.from(t.y), text: Array.from(t.text), textposition: t.textposition, color: t.marker.color, linea: t.marker.line,
                          porcentajes: Array.from(t.customdata), plantilla: t.hovertemplate, ejeY: e.layout.yaxis.title.text, ejeX: e.layout.xaxis.title.text,
                          hover: hover(id, 2) }; };
        return { orden, titulos: [texto('t-g-costo-aumentos'), texto('t-g-costo-reducciones')], subs: [sub('t-g-costo-aumentos'), sub('t-g-costo-reducciones')],
                 a: grafica('g-costo-aumentos'), r: grafica('g-costo-reducciones'),
                 fila: [document.getElementById('g-costo-aumentos').closest('.fila').querySelectorAll('section.tarjeta').length,
                        document.getElementById('g-costo-aumentos').closest('.fila') === document.getElementById('g-costo-reducciones').closest('.fila')
                        && document.getElementById('g-costo-reducciones').getBoundingClientRect().left < document.getElementById('g-costo-aumentos').getBoundingClientRect().left] };""")
    orden = info["orden"]
    i = orden.index("t-g-periodos-dir")
    verificar("histogramas de costo · modificados · quedan debajo de las gráficas de créditos y de periodos, en una fila de dos (reducciones a la izquierda, aumentos a la derecha)",
              orden[i + 1:i + 3] == ["t-g-costo-reducciones", "t-g-costo-aumentos"] and orden.index("t-g-creditos") < i and info["fila"] == [2, True], str(orden))
    verificar("histogramas de costo · modificados · títulos",
              info["titulos"] == ["AUMENTOS DE COSTO DE MATRÍCULA EN PROGRAMAS ACADÉMICOS", "REDUCCIONES DE COSTO DE MATRÍCULA EN PROGRAMAS ACADÉMICOS"], str(info["titulos"]))
    miles = lambda n: f"{n:,}".replace(",", ".")  # noqa: E731
    for clave, nombre, rangos in (("a", "aumentos", RANGOS_COSTO_AUMENTO), ("r", "reducciones", RANGOS_COSTO_REDUCCION)):
        g = info[clave]
        verificar(f"histogramas de costo · {nombre} · existe y es de barras verticales con una barra por rango", bool(g) and g["type"] == "bar" and len(g["y"]) == len(rangos), str(g and g["y"]))
        if not g:
            continue
        etiquetas = [f"Más de {a} %" if b is None else f"{a} a {b} %" for a, b in rangos]
        verificar(f"histogramas de costo · {nombre} · rangos del eje horizontal", g["x"] == etiquetas, f"{g['x']} vs {etiquetas}")
        verificar(f"histogramas de costo · {nombre} · ejes: variación porcentual y registros",
                  g["ejeY"] == "REGISTROS" and g["ejeX"].endswith("PORCENTUAL DEL COSTO DE MATRÍCULA"), f"{g['ejeX']} · {g['ejeY']}")
        verificar(f"histogramas de costo · {nombre} · barras amarillas con contorno ocre", g["color"] == AMARILLO and g["linea"] == {"color": OCRE, "width": 1}, f"{g['color']} {g['linea']}")
        verificar(f"histogramas de costo · {nombre} · el conteo se muestra sobre cada barra",
                  g["textposition"] == "outside" and g["text"] == [miles(v) for v in g["y"]], f"{g['textposition']} {g['text']} vs {g['y']}")
        total = sum(g["y"])
        esperado = [str(Decimal(v / total * 100).quantize(Decimal("0.1"), ROUND_HALF_UP)).replace(".", ",") + " %" for v in g["y"]]
        verificar(f"histogramas de costo · {nombre} · porcentaje de cada rango sobre el total ({miles(total)} registros)", g["porcentajes"] == esperado, f"{g['porcentajes']} vs {esperado}")
        verificar(f"histogramas de costo · {nombre} · las barras suman el total y los porcentajes suman 100 %",
                  total > 0 and abs(sum(float(p.split(" ")[0].replace(",", ".")) for p in g["porcentajes"]) - 100) <= 0.05 * len(g["y"]), f"{total} · {g['porcentajes']}")
        verificar(f"histogramas de costo · {nombre} · el tooltip informa registros y porcentaje del total", "registros" in g["plantilla"] and "%{customdata} del total" in g["plantilla"], g["plantilla"])
        texto_hover = re.sub(r"\s+", " ", g["hover"] or "")
        verificar(f"histogramas de costo · {nombre} · el tooltip con el cursor muestra el rango, los registros y el porcentaje",
                  etiquetas[2] in texto_hover and f"{miles(g['y'][2])} registros" in texto_hover and f"{g['porcentajes'][2]} del total" in texto_hover, texto_hover)
    verificar("histogramas de costo · las descripciones explican los límites de los rangos y la participación en el total",
              all("límite inferior" in s and "participación" in s and "costo de matrícula" in s for s in info["subs"]), str(info["subs"]))
    verificar("histogramas de costo · errores de consola", not q.errores(), str(q.errores()[:3]))


def probar_descripciones_graficas(d, base):
    """Las descripciones de las gráficas de departamentos y universidades son fijas: no mencionan 'Top 10' ni cambian al filtrar."""
    ids = {"index": ["g-deptos", "g-univ"], "nuevos": ["g-deptos", "g-instituciones"], "modificados": ["g-deptos", "g-instituciones"], "inactivos": ["g-deptos", "g-instituciones"]}
    leer = """return arguments[0].map(id => { const e = document.getElementById(id); return [e.closest('section').querySelector('.tarjeta-sub').textContent.trim(), e.data && e.data[0] ? e.data[0].y.length : 0]; });"""
    for pagina, graficas in ids.items():
        d.get("about:blank")
        q = Pagina(d, base, f"{pagina}.html")
        antes = q.js(leer, graficas)
        verificar(f"descripciones · {pagina} · sin referencia fija a 'Top 10' ni a un número de elementos",
                  all(not re.search(r"10|top|diez", s, re.I) for s, _ in antes), str([s for s, _ in antes]))
        d.get("about:blank")
        codigo = catalogos.UNINORTE if pagina == "index" else int(NOV[pagina]["CODIGO_INSTITUCION_PADRE"].value_counts().index[-1])   # una institución con pocos registros
        q = Pagina(d, base, f"{pagina}.html#universidad={codigo}")
        despues = q.js(leer, graficas)
        verificar(f"descripciones · {pagina} · con un filtro que reduce los elementos la descripción no cambia y las barras sí se reducen",
                  [s for s, _ in antes] == [s for s, _ in despues] and despues[1][1] < antes[1][1], f"{antes} → {despues}")
        verificar(f"descripciones · {pagina} · nunca más de 10 barras", all(n <= 10 for _, n in antes + despues), str([n for _, n in antes + despues]))


def probar_botones_sin_recorte(d, base):
    """En escritorio, el texto de cada botón de filtro (TODOS... y el de la gráfica de CINE) se lee completo, sin puntos suspensivos."""
    d.set_window_size(1400, 1000)
    for pagina in ("index", "nuevos", "modificados", "inactivos"):
        d.get("about:blank")
        q = Pagina(d, base, f"{pagina}.html")
        recortados = q.js("""return [...document.querySelectorAll('.ms-btn:not(.fs-btn) > span, #cine-ctrl .ms-btn > span')].filter(s => s.scrollWidth > s.clientWidth + 1).map(s => s.textContent.trim());""")
        verificar(f"botones · {pagina} · ningún texto de filtro queda recortado", not recortados, str(recortados))


def main():
    """Ejecuta todas las pruebas; retorna 0 si no hubo fallas."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--rapida", action="store_true", help="Prueba una muestra de opciones por filtro")
    args = ap.parse_args()
    consistencia_datos()
    tipografia_local()
    srv = servidor()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    d = navegador()
    try:
        probar_estructura(d, base)
        probar_alturas(d, base)
        probar_interfaz_filtros(d, base)
        probar_botones_sin_recorte(d, base)
        probar_descripciones_graficas(d, base)
        # Inicio
        probar_inicio_sin_tabla(d, base)
        p = Pagina(d, base, "index.html")
        p.claves = CLAVES_PAGINA["index"]; p.fe = C["fechas_ejecucion"]; p.nombre = "inicio"
        p.frames = [_historico_completo(), *NOV.values()]
        usar_mapa_programas(p.frames)
        comparar = lambda n, f, busqueda=None, fechas=None: comparar_inicio(p, n, f, busqueda, fechas)  # noqa: E731
        comparar("estado inicial", {})
        verificar("inicio · gráficas sin datos al iniciar", not p.estado()["vacias"], str(p.estado()["vacias"]))
        probar_filtros(p, comparar, [c for c in p.claves], args.rapida)
        probar_dependencias(p, comparar)
        probar_fechas(p, comparar)
        probar_combinaciones(p, comparar, True)
        probar_tablas_inicio(p)
        probar_cine_sync(p, None)
        probar_sin_punteadas(p)
        probar_orden_leyendas(p)
        probar_rendimiento(p)
        verificar("inicio · errores de consola", not p.errores(), str(p.errores()[:3]))
        # Navegación desde las tarjetas KPI
        for destino in ("nuevos", "modificados", "inactivos"):
            p.d.get(f"{base}/index.html"); Pagina.esperar_listo(p)
            p.d.find_element(By.CSS_SELECTOR, f".kpi.k-{destino}").click(); time.sleep(1)
            verificar(f"navegación · tarjeta {destino}", p.d.current_url.endswith(f"{destino}.html"), p.d.current_url)
        # Páginas de detalle
        for tipo in ("nuevos", "modificados", "inactivos"):
            q = Pagina(d, base, f"{tipo}.html")
            q.claves = CLAVES_PAGINA[tipo]; q.fe = C["fechas_ejecucion"]; q.nombre = tipo
            q.frames = [NOV[tipo]]
            usar_mapa_programas(q.frames)
            q.tipo = tipo
            comp = (lambda t, qq: (lambda n, f, busqueda=None, fechas=None: comparar_detalle(qq, t, n, f, busqueda, fechas)))(tipo, q)
            comp("estado inicial", {})
            verificar(f"{tipo} · gráficas sin datos al iniciar", not q.estado()["vacias"], str(q.estado()["vacias"]))
            probar_filtros(q, comp, q.claves, args.rapida)
            probar_dependencias(q, comp)
            probar_fechas(q, comp)
            probar_combinaciones(q, comp, False)
            probar_tabla(q, NOV[tipo])
            probar_exportacion(q, tipo)
            probar_cine_sync(q, tipo)
            probar_sin_punteadas(q)
            probar_orden_leyendas(q)
            probar_rendimiento(q)
            for nav in ("index.html", "nuevos.html", "modificados.html", "inactivos.html"):
                enlaces = q.d.find_elements(By.CSS_SELECTOR, f'.nav a[href="{nav}"]')
                verificar(f"{tipo} · enlace de navegación {nav}", len(enlaces) == 1)
            verificar(f"{tipo} · errores de consola", not q.errores(), str(q.errores()[:3]))
        probar_orden_filtros(d, base)
        probar_persistencia(d, base)
        probar_url(d, base)
        probar_ejecucion_sin_registros(d, base)
        probar_fecha_unica(d, base)
        probar_consistencia_visual(d, base)
        probar_colores_series(d, base)
        probar_sectores_nuevos(d, base)
        probar_titulos_pestana(d, base)
        probar_rango_temporal(d, base)
        probar_unidades_y_etiquetas(d, base)
        probar_histogramas_costo(d, base)
        probar_movil(d, base)
        probar_filtros_plegables(d, base)
        probar_boton_otro_monitor(d, base)
        probar_politica_de_contenido(d, base)
    finally:
        d.quit()
        srv.shutdown()
    fallas = [r for r in RESULTADOS if not r[1]]
    print(f"\nRESULTADO: {len(RESULTADOS) - len(fallas)} de {len(RESULTADOS)} verificaciones correctas · {len(fallas)} fallas")
    for nombre, _, detalle in fallas[:100]:
        print(f"  - {nombre}: {detalle}")
    return 1 if fallas else 0


if __name__ == "__main__":
    sys.exit(main())
