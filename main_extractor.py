from __future__ import annotations

import json
import ipaddress
import os
import random
import shutil
import socket
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import quote_plus, unquote, urlparse, parse_qsl, urlencode, urlunparse, urljoin

import requests
from google import genai
from google.genai import types
from supabase import Client, create_client

from extractor_core import canonical_url_key, classify_store_analysis, is_valid_ean13, merge_url_record, product_ean_evidence, root_domain, should_process_ean

OUTPUT_JSON = "urls_con_ean_verificado.json"
OUTPUT_TXT = "urls_verificadas.txt"
PRINT_LOCK = threading.Lock()

HEADERS_HTTP = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-AR,es;q=0.9,en;q=0.8",
    "Upgrade-Insecure-Requests": "1",
}

MARCAS_PROPIAS_EXCLUIR = {
    "CARREFOUR", "DIA", "DÍA", "GREAT VALUE", "BELL'S", "BELLS",
    "PRIMER PRECIO", "CHECKS", "ARO", "SIN MARCA", "GENERICO",
}

DOMINIOS_IGNORAR = {
    "google.com", "google.com.ar", "duckduckgo.com", "bing.com", "yahoo.com",
    "yimg.com", "mercadolibre.com.ar", "mercadolibre.com", "youtube.com",
    "facebook.com", "instagram.com", "tiktok.com", "wikipedia.org",
    "amazon.com", "ebay.com", "pinterest.com", "preciosclaros.gob.ar",
    "argentina.gob.ar", "vtex.com", "whatsapp.com", "twitter.com", "x.com",
    "linkedin.com", "apple.com", "tiendanube.com", "mitiendanube.com",
    "barcode-list.com", "digit-eyes.com", "upcitemdb.com", "go-upc.com",
}

EXTENSIONES_IGNORAR = (".pdf", ".jpg", ".jpeg", ".png", ".webp", ".xml", ".xls", ".xlsx", ".csv")


def obtener_cliente_supabase() -> Optional[Client]:
    url = os.getenv("SUPABASE_URL", "").strip()
    key = os.getenv("SUPABASE_KEY", "").strip() or os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not url or not key:
        return None
    return create_client(url, key)


def limpiar_netloc(netloc: str) -> str:
    limpio = netloc.strip().lower()
    if ":" in limpio:
        limpio = limpio.split(":")[0]
    return limpio


def extraer_dominio(url: str) -> str:
    try:
        parsed = urlparse(url.strip())
        return (parsed.hostname or "").lower().rstrip(".")
    except (TypeError, ValueError):
        return ""


def dominio_raiz(netloc: str) -> str:
    """Agrupa subdominios respetando sufijos públicos multilabel frecuentes."""
    return root_domain(limpiar_netloc(netloc))


def limpiar_url(url: str) -> str:
    """Elimina tracking sin perder parámetros funcionales del producto."""
    try:
        parsed = urlparse(url.strip())
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            return ""
        host = (parsed.hostname or "").lower().rstrip(".")
        if not host:
            return ""
        netloc = f"[{host}]" if ":" in host else host
        port = parsed.port
        if port and not ((parsed.scheme.lower() == "https" and port == 443) or (parsed.scheme.lower() == "http" and port == 80)):
            netloc += f":{port}"
        tracking = {"gclid", "dclid", "fbclid", "gbraid", "wbraid", "msclkid", "srsltid", "yclid", "mc_cid", "mc_eid", "_ga", "_gl"}
        pairs = [
            (k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
            if not k.lower().startswith("utm_") and k.lower() not in tracking
        ]
        pairs.sort(key=lambda item: (item[0].lower(), item[1]))
        return urlunparse((parsed.scheme.lower(), netloc, parsed.path or "/", "", urlencode(pairs, doseq=True), ""))
    except (TypeError, ValueError):
        return ""


def es_url_candidata_valida(url: str, excluir_raices: Set[str]) -> bool:
    dom = extraer_dominio(url)
    if not dom or "." not in dom:
        return False
    raiz = dominio_raiz(dom)
    if raiz in excluir_raices or raiz in DOMINIOS_IGNORAR:
        return False
    if not raiz.endswith((".ar", ".com", ".net", ".org", ".co.uk", ".com.au")):
        return False
    path_lower = urlparse(url).path.lower()
    if path_lower in ("", "/") or path_lower.endswith(EXTENSIONES_IGNORAR):
        return False
    return True


def cargar_relaciones_ean_conocidas() -> Tuple[Dict[str, Set[str]], Set[str]]:
    """Indexa EANs por URL canónica y separa las URLs definitivamente descartadas."""
    eans_por_url: Dict[str, Set[str]] = defaultdict(set)
    urls_rechazadas: Set[str] = set()

    for filename in (OUTPUT_JSON, "urls_en_revision.json"):
        if not os.path.exists(filename):
            continue
        with open(filename, "r", encoding="utf-8") as f:
            data = json.load(f)
        records = (
            data.get("todas_las_urls_verificadas", [])
            if filename == OUTPUT_JSON
            else (data.get("urls", []) if isinstance(data, dict) else [])
        )
        for item in records:
            key = canonical_url_key(str(item.get("url") or ""))
            if not key:
                continue
            eans = item.get("eans_asociados") or [item.get("ean_buscado") or item.get("ean") or ""]
            for ean in eans:
                if ean:
                    eans_por_url[key].add(str(ean))
            for relation in item.get("relaciones_ean") or []:
                if isinstance(relation, dict) and relation.get("ean"):
                    eans_por_url[key].add(str(relation["ean"]))

    if os.path.exists("urls_descartadas.json"):
        with open("urls_descartadas.json", "r", encoding="utf-8") as f:
            data = json.load(f)
        records = data.get("urls", []) if isinstance(data, dict) else []
        for item in records:
            key = canonical_url_key(str(item.get("url") or ""))
            if key:
                urls_rechazadas.add(key)

    return eans_por_url, urls_rechazadas


def cargar_urls_conocidas() -> Set[str]:
    conocidas = set()
    if os.path.exists(OUTPUT_JSON):
        try:
            with open(OUTPUT_JSON, "r", encoding="utf-8") as f:
                data = json.load(f)
                for u_item in data.get("todas_las_urls_verificadas", []):
                    u = u_item.get("url")
                    if u:
                        known_url = u.strip()
                        conocidas.add(known_url)
                        key = canonical_url_key(known_url)
                        if key:
                            conocidas.add(key)
        except Exception as e:
            print(f"[Aviso] Error leyendo {OUTPUT_JSON}: {e}")

    if os.path.exists(OUTPUT_TXT):
        try:
            with open(OUTPUT_TXT, "r", encoding="utf-8") as f:
                for line in f:
                    u = line.strip()
                    if u:
                        conocidas.add(u)
                        key = canonical_url_key(u)
                        if key:
                            conocidas.add(key)
        except Exception as e:
            print(f"[Aviso] Error leyendo {OUTPUT_TXT}: {e}")

    # Las URLs en revisión y las descartadas también son conocidas: no se vuelven a buscar
    # en cada corrida. Las de revisión se reevalúan mediante su estado de tienda.
    for filename in ("urls_en_revision.json", "urls_descartadas.json"):
        if os.path.exists(filename):
            try:
                with open(filename, "r", encoding="utf-8") as f:
                    data = json.load(f)
                for item in (data.get("urls", []) if isinstance(data, dict) else []):
                    url = str(item.get("url") or "").strip()
                    if url:
                        conocidas.add(url)
                        key = canonical_url_key(url)
                        if key:
                            conocidas.add(key)
            except (OSError, ValueError, TypeError) as e:
                raise RuntimeError(f"Estado persistente inválido en {filename}: {e}") from e

    try:
        os.makedirs("/tmp", exist_ok=True)
        with open("/tmp/urls_ya_conocidas.txt", "w", encoding="utf-8") as f:
            for u in sorted(conocidas):
                f.write(u + "\n")
        print(f"[Init] {len(conocidas)} URLs ya conocidas cargadas y guardadas en /tmp/urls_ya_conocidas.txt")
    except Exception as e:
        print(f"[Aviso] No se pudo escribir /tmp/urls_ya_conocidas.txt: {e}")

    return conocidas


# ==============================================================================
# 1. SELECCIÓN DE EANS DESDE SUPABASE (CATALOGO_COMPLETO Y PRODUCTOS_VALIDOS)
# ==============================================================================
def obtener_eans_muestra(
    cantidad: int = 40,
    estado_eans: Optional[Dict[str, Any]] = None,
) -> Tuple[List[Dict[str, str]], Set[str]]:
    sb = obtener_cliente_supabase()
    if not sb:
        raise RuntimeError("No se encontró SUPABASE_URL o SUPABASE_KEY en el entorno.")

    print("[Supabase] Obteniendo store_urls existentes desde 'productos_validos'...")
    stores_existentes: Set[str] = set()
    offset = 0
    limit = 1000
    while True:
        resp = sb.table("productos_validos").select("store_url").range(offset, offset + limit - 1).execute()
        rows = resp.data or []
        for row in rows:
            store_url = row.get("store_url")
            if store_url:
                root = dominio_raiz(extraer_dominio(store_url))
                if root:
                    stores_existentes.add(root)
        if len(rows) < limit:
            break
        offset += len(rows)

    print("[Supabase] Obteniendo EANs de 13 dígitos desde 'catalogo_completo'...")
    pool: List[Dict[str, str]] = []
    seen_eans: Set[str] = set()
    offset = 0
    limit = 1000
    fetched_total = 0
    estado_eans = estado_eans or {}
    while fetched_total < 100000:
        resp = sb.table("catalogo_completo").select("ean, nombre, marca, cat1, cat2").range(offset, offset + limit - 1).execute()
        rows = resp.data or []
        if not rows:
            break
        for row in rows:
            ean = re.sub(r"\D", "", str(row.get("ean") or ""))
            if not is_valid_ean13(ean) or ean in seen_eans:
                continue
            marca = " ".join(str(row.get("marca") or "").upper().split())
            # Comparación exacta: no excluir marcas legítimas que contengan "DIA" como parte del nombre.
            if not marca or marca in MARCAS_PROPIAS_EXCLUIR:
                continue
            if not should_process_ean(estado_eans.get(ean), datetime.now(timezone.utc).isoformat()):
                continue
            nombre = str(row.get("nombre") or "").strip()
            cat1 = str(row.get("cat1") or "").strip()
            cat2 = str(row.get("cat2") or "").strip()
            seen_eans.add(ean)
            pool.append({
                "ean": ean,
                "nombre": nombre,
                "marca": marca,
                "cat1": cat1,
                "rubro": f"{cat1} > {cat2}" if cat1 and cat2 else (cat1 or cat2 or "General"),
            })
        fetched_total += len(rows)
        offset += len(rows)
        if len(rows) < limit:
            break
    random.shuffle(pool)
    print(f"[Supabase] {len(pool)} EANs nuevos o con reintento vencido; {len(stores_existentes)} dominios existentes.")
    return pool[:cantidad], stores_existentes


# ==============================================================================
# 2. BUSCADOR WEB POR EAN EXACTO (YAHOO AR CON SESIÓN Y FALLBACK)
# ==============================================================================
def crear_sesion_busqueda() -> requests.Session:
    s = requests.Session()
    s.headers.update(HEADERS_HTTP)
    try:
        s.get("https://ar.search.yahoo.com/", timeout=10)
    except Exception:
        pass
    return s


def buscar_urls_por_ean(sesion: requests.Session, ean: str) -> Tuple[List[str], str]:
    urls_raw: List[str] = []
    consultas = [f'"{ean}"', ean]
    diagnostico = "ERR"

    for q_idx, consulta in enumerate(consultas):
        url_search = f"https://ar.search.yahoo.com/search?p={quote_plus(consulta)}"
        try:
            resp = sesion.get(url_search, timeout=12)
            diagnostico = f"HTTP {resp.status_code}"
            if resp.status_code == 200:
                for enc in re.findall(r"RU=([^/\"'&]+)", resp.text):
                    dec = unquote(enc)
                    if dec.startswith("http"):
                        urls_raw.append(dec)
                for u in re.findall(r'href="(https?://[^"]+)"', resp.text):
                    if "yahoo.com" not in u and "yimg.com" not in u:
                        urls_raw.append(u)
                if urls_raw:
                    break
            elif resp.status_code in (429, 500, 502, 503) and q_idx == 0:
                time.sleep(3.5)
                continue
        except Exception as e:
            diagnostico = f"ERR({type(e).__name__})"

    return urls_raw, f"{diagnostico} ({len(urls_raw)} raw)"


# ==============================================================================
# 3. INSPECCIÓN REAL DE CADA URL (VERIFICA EAN EN HTML + PLATAFORMA + UBICACIÓN)
# ==============================================================================
def detectar_plataforma(html_lower: str, headers_lower: str) -> str:
    if "vtex" in headers_lower or "vtexassets.com" in html_lower or "vteximg.com.br" in html_lower or "vtex-" in html_lower:
        return "VTEX"
    if "mitiendanube.com" in html_lower or "tiendanube.com" in html_lower or "d26lpennugtm8s.cloudfront.net" in html_lower:
        return "Tienda Nube"
    if "woocommerce" in html_lower or "wp-content/plugins/woocommerce" in html_lower:
        return "WooCommerce"
    if "cdn.shopify.com" in html_lower or "shopify.theme" in html_lower:
        return "Shopify"
    if "magento_" in html_lower or "mage/cookies" in html_lower or "varien" in html_lower:
        return "Magento"
    if "prestashop" in html_lower:
        return "PrestaShop"
    if "__next_data__" in html_lower or "/_next/static" in html_lower:
        return "Next.js / React"
    return "A medida / Otro"


def analizar_ubicacion_ean(html_raw: str, ean: str) -> List[str]:
    ubicaciones: List[str] = []

    bloques_jsonld = re.findall(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html_raw,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if any(ean in b for b in bloques_jsonld):
        ubicaciones.append("JSON-LD (Schema.org)")

    metas = re.findall(r"<meta[^>]+>", html_raw, flags=re.IGNORECASE)
    if any(ean in m for m in metas):
        ubicaciones.append("Meta tag")

    sin_scripts = re.sub(
        r"<(script|style)[^>]*>.*?</\1>",
        " ",
        html_raw,
        flags=re.DOTALL | re.IGNORECASE,
    )
    texto_visible = re.sub(r"<[^>]+>", " ", sin_scripts)
    if ean in texto_visible:
        ubicaciones.append("Texto visible HTML")

    scripts_todos = re.findall(
        r"<script[^>]*>(.*?)</script>",
        html_raw,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if any(ean in s for s in scripts_todos) and "JSON-LD (Schema.org)" not in ubicaciones:
        ubicaciones.append("Script / Variable JS")

    if not ubicaciones and ean in html_raw:
        ubicaciones.append("Atributo HTML")

    return ubicaciones


def host_publico_para_fetch(host: str) -> bool:
    host = (host or "").strip().lower().rstrip(".")
    if not host or host == "localhost" or host.endswith((".local", ".internal", ".localhost")):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        if "." not in host:
            return False
        try:
            resolved = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
            addresses = {entry[4][0] for entry in resolved if entry and entry[4]}
            return bool(addresses) and all(
                ipaddress.ip_address(address.split("%", 1)[0]).is_global
                for address in addresses
            )
        except (OSError, ValueError):
            # DNS ausente/ambiguo: fallar cerrado y no enviar la petición HTTP.
            return False


def get_con_redirecciones_seguras(url: str, max_redirects: int = 5):
    current = url
    for _ in range(max_redirects + 1):
        parsed = urlparse(current)
        if parsed.scheme not in {"http", "https"} or not host_publico_para_fetch(parsed.hostname or ""):
            return None
        response = requests.get(
            current,
            headers=HEADERS_HTTP,
            timeout=(8, 16),
            allow_redirects=False,
        )
        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get("Location")
            response.close()
            if not location:
                return None
            current = urljoin(current, location)
            continue
        return response
    return None


def verificar_url_con_ean(
    url: str,
    item_ean: Any,
    excluir_raices: Set[str],
) -> Dict[str, Any]:
    items_ean = item_ean if isinstance(item_ean, list) else [item_ean]
    items_ean = [item for item in items_ean if item]
    if not items_ean:
        return {"ean_presente_en_html": False}
    principal = items_ean[0]
    resultado: Dict[str, Any] = {
        "url": url,
        "dominio": extraer_dominio(url),
        "dominio_raiz": dominio_raiz(extraer_dominio(url)),
        "ean_buscado": principal["ean"],
        "producto_referencia": principal["nombre"],
        "rubro": principal["rubro"],
        "ean_presente_en_html": False,
        "ubicacion_ean": [],
        "plataforma": "",
        "tiene_precio_visible": False,
        "http_status": 0,
        "_html_raw": "",
    }

    try:
        resp = get_con_redirecciones_seguras(url)
        if resp is None:
            return resultado
        resultado["http_status"] = resp.status_code
        url_final = limpiar_url(resp.url) or url
        dom_final = extraer_dominio(url_final)
        raiz_final = dominio_raiz(dom_final)
        if raiz_final in excluir_raices or raiz_final in DOMINIOS_IGNORAR:
            return resultado
        resultado["url"] = url_final
        resultado["dominio"] = dom_final
        resultado["dominio_raiz"] = raiz_final
        if resp.status_code != 200:
            return resultado

        html_raw = resp.text
        coincidencias = []
        for item in items_ean:
            ean_actual = item["ean"]
            evidencia_actual = product_ean_evidence(html_raw, ean_actual, url_final)
            if evidencia_actual.get("valid"):
                coincidencias.append({
                    "ean": ean_actual,
                    "producto": item.get("nombre", ""),
                    "rubro": item.get("rubro", ""),
                    "evidencia": evidencia_actual,
                })
        if not coincidencias:
            with PRINT_LOCK:
                print(f"  [sin-ean-producto] {dom_final} -> no hay EAN vinculado a datos de producto")
            return resultado

        ean = coincidencias[0]["ean"]
        evidencia = coincidencias[0]["evidencia"]
        html_lower = html_raw.lower()
        headers_lower = " ".join(f"{k}:{v}" for k, v in resp.headers.items()).lower()
        ubicaciones = []
        for coincidencia in coincidencias:
            for ubicacion in coincidencia["evidencia"].get("locations", []):
                if ubicacion not in ubicaciones:
                    ubicaciones.append(ubicacion)
        # Retener la explicación antigua cuando aporta datos, pero no usarla como criterio de aceptación.
        for ubicacion in analizar_ubicacion_ean(html_raw, ean):
            if ubicacion not in ubicaciones:
                ubicaciones.append(ubicacion)

        plataforma = detectar_plataforma(html_lower, headers_lower)
        tiene_precio = bool(re.search(r"\$\s*\d[\d\.,]*", html_raw)) or ('"price"' in html_lower)
        resultado["ean_presente_en_html"] = True
        resultado["ean_buscado"] = ean
        resultado["eans_asociados"] = list(dict.fromkeys(x["ean"] for x in coincidencias))
        resultado["relaciones_ean"] = coincidencias
        resultado["evidencia_ean"] = {
            x["ean"]: {
                "method": x["evidencia"].get("method"),
                "confidence": x["evidencia"].get("confidence"),
            } for x in coincidencias
        }
        resultado["producto_referencia"] = coincidencias[0]["producto"]
        resultado["rubro"] = coincidencias[0]["rubro"]
        resultado["ubicacion_ean"] = ubicaciones
        resultado["plataforma"] = plataforma
        resultado["tiene_precio_visible"] = tiene_precio
        resultado["_html_raw"] = html_raw
        with PRINT_LOCK:
            print(f"  [OK EAN PRODUCTO] {url_final} | {raiz_final} | EANs: {', '.join(resultado['eans_asociados'])}")
    except requests.RequestException as e:
        resultado["_retryable_failure"] = True
        with PRINT_LOCK:
            print(f"  [error-http] {resultado['dominio']} -> {type(e).__name__}")
    except Exception as e:
        resultado["_retryable_failure"] = True
        with PRINT_LOCK:
            print(f"  [error ] {resultado['dominio']} -> {type(e).__name__}")
    finally:
        try:
            if "resp" in locals() and resp is not None:
                resp.close()
        except Exception:
            pass
    return resultado


# ==============================================================================
# 3.1 ANÁLISIS CON GEMINI (SDK google-genai)
# ==============================================================================
def extraer_fragmentos_html(html_raw: str, ean: str) -> str:
    fragmentos = []

    # 1. JSON-LD
    bloques_jsonld = re.findall(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html_raw,
        flags=re.DOTALL | re.IGNORECASE,
    )
    for b in bloques_jsonld:
        if ean in b:
            fragmentos.append(f"--- JSON-LD ---\n{b[:1500]}")

    # 2. Meta tags
    metas = re.findall(r"<meta[^>]+>", html_raw, flags=re.IGNORECASE)
    for m in metas:
        if ean in m:
            fragmentos.append(f"--- META TAG ---\n{m}")

    # 3. Scripts con EAN
    scripts = re.findall(
        r"<script[^>]*>(.*?)</script>",
        html_raw,
        flags=re.DOTALL | re.IGNORECASE,
    )
    for s in scripts:
        if ean in s:
            fragmentos.append(f"--- SCRIPT JS ---\n{s[:1500]}")

    # 4. Contexto alrededor del EAN
    idx = html_raw.find(ean)
    if idx != -1:
        inicio = max(0, idx - 500)
        fin = min(len(html_raw), idx + 500)
        contexto = html_raw[inicio:fin]
        fragmentos.append(f"--- CONTEXTO HTML ALREDEDOR DEL EAN ---\n{contexto}")

    # 5. Enlaces de categorías
    enlaces = re.findall(
        r'<a\s+[^>]*href=["\']([^"\']*(?:categoria|cat|collection|catalog|productos|shop|store|departamento)[^"\']*)["\'][^>]*>(.*?)</a>',
        html_raw,
        flags=re.IGNORECASE | re.DOTALL,
    )
    enlaces_str = "\n".join(f"- URL: {href} | Texto: {re.sub(r'<[^>]+>', '', txt).strip()}" for href, txt in enlaces[:30])
    if enlaces_str:
        fragmentos.append(f"--- ENLACES DE CATEGORÍAS/NAVEGACIÓN ---\n{enlaces_str}")

    return "\n\n".join(fragmentos) if fragmentos else f"--- HTML RAW PARCIAL ---\n{html_raw[:3000]}"


def analizar_tienda_con_gemini(dominio_raiz: str, html_raw: str, ean: str) -> Dict[str, Any]:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return {}

    try:
        client = genai.Client(api_key=api_key)
    except Exception as e:
        print(f"[Gemini Error] No se pudo inicializar genai client para {dominio_raiz}: {e}")
        return {}

    fragmentos = extraer_fragmentos_html(html_raw, ean)

    prompt = (
        f"Analiza el dominio '{dominio_raiz}' y los fragmentos HTML donde aparece el EAN {ean}.\n"
        "Clasifica si vende productos directamente con catálogo propio, o si es comparador/agregador, directorio, "
        "base de datos, sitio informativo o portal sin venta directa. No marques como no-tienda un sitio bloqueado, "
        "con CAPTCHA, timeout o HTML insuficiente: en esos casos usa null.\n"
        f"Devuelve ÚNICAMENTE un objeto JSON válido con la siguiente estructura exacta:\n"
        "{\n"
        '  "es_tienda_real": boolean|null,\n'
        '  "motivo_descarte": string,\n'
        '  "estrategia_recomendada": "api_vtex" | "api_woocommerce" | "api_shopify" | "json_ld" | "next_data" | "html_css",\n'
        '  "campos_detectados": {\n'
        '    "ean": string,\n'
        '    "nombre": string,\n'
        '    "marca": string,\n'
        '    "precio": string,\n'
        '    "cat1": string,\n'
        '    "cat2": string,\n'
        '    "imagen": string\n'
        "  },\n"
        '  "urls_categorias_muestra": [string]\n'
        "}\n\n"
        f"Fragmentos HTML:\n{fragmentos}"
    )

    models_a_probar = ["gemini-3.1-flash-lite", "gemini-2.5-flash"]
    respuesta_texto = None

    for modelo in models_a_probar:
        try:
            print(f"[Gemini] Analizando tienda {dominio_raiz} con modelo {modelo}...")
            response = client.models.generate_content(
                model=modelo,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.1,
                ),
            )
            respuesta_texto = response.text
            if respuesta_texto:
                break
        except Exception as e:
            print(f"[Gemini Aviso] Modelo {modelo} falló por cuota/timeout/error para {dominio_raiz}: {e}")
            time.sleep(1.5)

    if not respuesta_texto:
        print(f"[Gemini Aviso] Gemini falló o agotó modelos para {dominio_raiz}. Se continúa sin análisis.")
        return {}

    try:
        texto_limpio = respuesta_texto.strip()
        if texto_limpio.startswith("```"):
            texto_limpio = re.sub(r"^```(?:json)?\s*", "", texto_limpio)
            texto_limpio = re.sub(r"\s*```$", "", texto_limpio)
        analisis_json = json.loads(texto_limpio)
        return analisis_json
    except Exception as e:
        print(f"[Gemini Error] Error parseando JSON de Gemini para {dominio_raiz}: {e}")
        return {}


def respaldar_historico_una_vez() -> None:
    """Preserva los archivos originales antes de la primera migración de calidad."""
    os.makedirs("backups", exist_ok=True)
    copias = (
        (OUTPUT_JSON, os.path.join("backups", "urls_con_ean_verificado.pre_quality_fix.json")),
        (OUTPUT_TXT, os.path.join("backups", "urls_verificadas.pre_quality_fix.txt")),
    )
    for origen, destino in copias:
        if os.path.isfile(origen) and not os.path.exists(destino):
            shutil.copy2(origen, destino)
            print(f"[Backup] Histórico original preservado en {destino}")


def guardar_atomico_texto(ruta_destino: str, contenido: str) -> None:
    tmp_path = f"{ruta_destino}.{os.getpid()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(contenido)
        f.flush()
        os.fsync(f.fileno())
    for _ in range(10):
        try:
            os.replace(tmp_path, ruta_destino)
            return
        except PermissionError:
            time.sleep(0.25)
    os.replace(tmp_path, ruta_destino)

def atomic_write_json(path: str, payload: Any) -> None:
    guardar_atomico_texto(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def enviar_notificacion_telegram(
    token: str,
    chat_id: str,
    nuevas_count: int,
    total_urls: int,
    total_tiendas: int,
    urls_verificadas: List[Dict[str, Any]],
    tiendas_ordenadas: List[Dict[str, Any]],
) -> None:
    if not token or not chat_id or nuevas_count == 0:
        return

    tiendas_corrida = defaultdict(int)
    for item in urls_verificadas:
        raiz = item["dominio_raiz"]
        tiendas_corrida[raiz] += 1

    desglose_lines = []
    for dom, count in sorted(tiendas_corrida.items(), key=lambda x: x[1], reverse=True):
        desglose_lines.append(f"• <b>{dom}</b>: {count} URL(s)")

    muestras = [item["url"] for item in urls_verificadas[:5]]
    muestras_str = "\n".join(f"🔗 {u}" for u in muestras)

    # Resumen de análisis Gemini para la corrida o tiendas nuevas
    gemini_analizadas_count = sum(1 for t in tiendas_ordenadas if t.get("dominio") in tiendas_corrida and t.get("analisis_gemini"))
    gemini_summary_lines = []
    for t in tiendas_ordenadas:
        if t.get("dominio") in tiendas_corrida and t.get("analisis_gemini"):
            analisis = t["analisis_gemini"]
            est = analisis.get("estrategia_recomendada", "N/A")
            real = "Sí" if analisis.get("es_tienda_real") else "No"
            gemini_summary_lines.append(f"• <b>{t['dominio']}</b>: Real={real} | Estrategia: <code>{est}</code>")

    mensaje = (
        f"🚨 <b>Extractor de URLs por EAN - Nuevas URLs encontradas</b>\n\n"
        f"📊 <b>Resumen de la corrida:</b>\n"
        f"• Nuevas URLs verificadas: <b>{nuevas_count}</b>\n"
        f"• Total acumulado URLs: <b>{total_urls}</b>\n"
        f"• Total acumulado Tiendas: <b>{total_tiendas}</b>\n"
        f"• Tiendas analizadas por Gemini: <b>{gemini_analizadas_count}</b>\n\n"
        f"🛒 <b>Desglose de tiendas (esta corrida):</b>\n"
        + ("\n".join(desglose_lines) if desglose_lines else "Ninguna") + "\n\n"
    )

    if gemini_summary_lines:
        mensaje += (
            f"🤖 <b>Análisis Gemini (tiendas nuevas):</b>\n"
            + "\n".join(gemini_summary_lines[:10]) + "\n\n"
        )

    mensaje += (
        f"🌐 <b>Ejemplos de URLs nuevas (hasta 5):</b>\n"
        + (muestras_str if muestras_str else "Ninguna")
    )

    url_api = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": mensaje,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        resp = requests.post(url_api, json=payload, timeout=10)
        if resp.status_code == 200:
            print("[Telegram] Notificación enviada exitosamente.")
        else:
            print(f"[Telegram Aviso] Error al enviar notificación: HTTP {resp.status_code} - {resp.text}")
    except Exception as e:
        print(f"[Telegram Error] Excepción al enviar notificación: {e}")


# ==============================================================================
# 4. ORQUESTACIÓN PRINCIPAL (ACUMULATIVA + ESCRITURA ATÓMICA)
# ==============================================================================
def main() -> None:
    try:
        cant = max(1, min(int(os.getenv("CANTIDAD_EANS", "40").strip()), 500))
    except ValueError:
        cant = 40

    try:
        max_workers = max(1, min(int(os.getenv("VERIFICATION_WORKERS", "5").strip()), 10))
    except ValueError:
        max_workers = 5

    try:
        pause_min = max(1.0, float(os.getenv("YAHOO_PAUSE_MIN", "3.0").strip()))
        pause_max = max(pause_min, float(os.getenv("YAHOO_PAUSE_MAX", "6.0").strip()))
    except ValueError:
        pause_min, pause_max = 3.0, 6.0

    respaldar_historico_una_vez()
    print(f"\n[0/3] Cargando URLs y estado persistente de EAN...")
    cargar_urls_conocidas()  # escribe el índice canónico de diagnóstico en /tmp
    eans_por_url_conocida, urls_rechazadas = cargar_relaciones_ean_conocidas()
    estado_eans = {}
    if os.path.exists("ean_processing_state.json"):
        with open("ean_processing_state.json", "r", encoding="utf-8") as f:
            estado_eans = json.load(f)
    if not isinstance(estado_eans, dict):
        raise RuntimeError("ean_processing_state.json tiene formato inválido; se detiene sin sobrescribir.")
    store_state_persisted = {}
    if os.path.exists("store_classification_state.json"):
        with open("store_classification_state.json", "r", encoding="utf-8") as f:
            store_state_persisted = json.load(f)
    if not isinstance(store_state_persisted, dict):
        raise RuntimeError("store_classification_state.json tiene formato inválido.")
    dominios_no_comerciales = {
        domain for domain, item in store_state_persisted.items()
        if isinstance(item, dict) and item.get("status") == "NON_RETAIL"
    }

    print(f"\n[1/3] Seleccionando {cant} EANs pendientes desde Supabase...")
    muestra, ya_conocidos = obtener_eans_muestra(cantidad=cant, estado_eans=estado_eans)
    ya_conocidos.update(dominios_no_comerciales)
    print(f"      Dominios omitidos por Supabase + clasificación no comercial: {len(ya_conocidos)}")

    urls_candidatas: Dict[str, Dict[str, Any]] = {}
    sesion = crear_sesion_busqueda()

    print(f"\n[2/3] Buscando {len(muestra)} EANs exactos en la web...")
    for idx, item in enumerate(muestra, 1):
        estado_eans[item["ean"]] = {
            "status": "SEARCHING",
            "producto": item.get("nombre", ""),
            "marca": item.get("marca", ""),
            "last_attempt": datetime.now(timezone.utc).isoformat(),
            "retry_at": None,
        }
        atomic_write_json("ean_processing_state.json", estado_eans)
        urls_raw, diag = buscar_urls_por_ean(sesion, item["ean"])
        estado_eans[item["ean"]]["search_ok"] = ("HTTP 200" in diag)
        estado_eans[item["ean"]]["candidate_count"] = 0
        atomic_write_json("ean_processing_state.json", estado_eans)
        nuevas_en_paso = 0
        for u_raw in urls_raw:
            u_limpia = limpiar_url(u_raw)
            if not u_limpia or not es_url_candidata_valida(u_limpia, ya_conocidos):
                continue
            clave_url = canonical_url_key(u_limpia)
            if not clave_url:
                continue
            # Ya existe el mismo vínculo: no volver a descargarlo. Si es un EAN nuevo
            # sobre una URL aprobada, sí se verifica para guardar la relación adicional.
            if clave_url in urls_rechazadas:
                continue
            if item["ean"] in eans_por_url_conocida.get(clave_url, set()):
                continue
            if clave_url not in urls_candidatas:
                urls_candidatas[clave_url] = {"url": u_limpia, "items": {item["ean"]: item}}
                nuevas_en_paso += 1
            else:
                urls_candidatas[clave_url]["items"][item["ean"]] = item
            estado_eans[item["ean"]]["candidate_count"] = int(estado_eans[item["ean"]].get("candidate_count", 0)) + 1

        print(
            f"      ({idx}/{len(muestra)}) [{item['cat1']}] {item['ean']} "
            f"({item['nombre'][:25]}...) | {diag} | +{nuevas_en_paso} URLs nuevas (Total candidatas: {len(urls_candidatas)})"
        )
        if idx < len(muestra):
            time.sleep(random.uniform(pause_min, pause_max))

    print(f"\n[3/3] Entrando al análisis de {len(urls_candidatas)} URLs candidatas nuevas en paralelo (workers: {max_workers})...")
    urls_verificadas: List[Dict[str, Any]] = []

    eans_con_error_temporal = set()
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futuros = {
            pool.submit(verificar_url_con_ean, candidate["url"], list(candidate["items"].values()), ya_conocidos): candidate
            for candidate in urls_candidatas.values()
        }
        for fut in as_completed(futuros):
            candidate = futuros[fut]
            res = fut.result()
            if res.get("ean_presente_en_html"):
                final_key = canonical_url_key(res.get("url", ""))
                if final_key:
                    urls_verificadas.append(res)
            elif res.get("_retryable_failure") or res.get("http_status") in {408, 425, 429, 500, 502, 503, 504}:
                eans_con_error_temporal.update(candidate["items"].keys())

    # Deduplicar también después de resolver redirecciones. Una URL final puede
    # haberse descubierto mediante distintas URLs de Yahoo o EAN distintos.
    verificadas_por_clave: Dict[str, Dict[str, Any]] = {}
    for record in urls_verificadas:
        key = canonical_url_key(record.get("url", ""))
        if not key:
            continue
        if key in verificadas_por_clave:
            verificadas_por_clave[key] = merge_url_record(verificadas_por_clave[key], record)
        else:
            verificadas_por_clave[key] = record
    urls_verificadas = list(verificadas_por_clave.values())

    # Persistir el resultado de cada EAN: éxito definitivo, sin resultados con reintento,
    # o fallo transitorio. Un SEARCHING abandonado se vuelve elegible al siguiente ciclo.
    eans_verificados = {
        ean for u in urls_verificadas
        for ean in (u.get("eans_asociados") or [u.get("ean_buscado")])
    }
    for item in muestra:
        ean = item["ean"]
        current_status = estado_eans.get(ean, {})
        if ean in eans_verificados:
            current_status.update({"status": "PROCESSED", "retry_at": None, "verified_at": datetime.now(timezone.utc).isoformat()})
        elif not current_status.get("search_ok") or ean in eans_con_error_temporal:
            current_status.update({
                "status": "FAILED",
                "retry_at": (datetime.now(timezone.utc) + timedelta(hours=8)).isoformat(),
                "verified_at": datetime.now(timezone.utc).isoformat(),
            })
        else:
            has_candidates = int(current_status.get("candidate_count", 0)) > 0
            current_status.update({
                "status": "NO_VALID_PRODUCT_URL" if has_candidates else "NO_RESULTS",
                "retry_at": (
                    datetime.now(timezone.utc) + timedelta(days=30 if has_candidates else 45)
                ).isoformat(),
                "verified_at": datetime.now(timezone.utc).isoformat(),
            })
        estado_eans[ean] = current_status
    atomic_write_json("ean_processing_state.json", estado_eans)

    tiendas_previas_map: Dict[str, Dict[str, Any]] = {}
    urls_previas_map: Dict[str, Dict[str, Any]] = {}
    total_eans_previos = 0
    total_candidatas_previas = 0

    if os.path.exists(OUTPUT_JSON):
        try:
            with open(OUTPUT_JSON, "r", encoding="utf-8") as f:
                data_prev = json.load(f)
            total_eans_previos = int(data_prev.get("total_eans_buscados", 0))
            total_candidatas_previas = int(data_prev.get("total_urls_candidatas_visitadas", 0))
            for u_item in data_prev.get("todas_las_urls_verificadas", []):
                if u_item.get("url"):
                    key = canonical_url_key(u_item["url"]) or u_item["url"]
                    urls_previas_map[key] = u_item
            for t_item in data_prev.get("tiendas_agrupadas", []):
                if t_item.get("dominio"):
                    tiendas_previas_map[t_item["dominio"]] = t_item
        except Exception as e:
            raise RuntimeError(
                f"No se pudo leer el histórico {OUTPUT_JSON}; se detiene para no sobrescribir datos: {e}"
            ) from e

    legacy_url_keys = set(urls_previas_map.keys())
    for item in urls_verificadas:
        key = canonical_url_key(item["url"]) or item["url"]
        if key not in urls_previas_map:
            urls_previas_map[key] = item
        else:
            existing = urls_previas_map[key]
            urls_previas_map[key] = merge_url_record(existing, item)

    todas_urls_combinadas = list(urls_previas_map.values())

    por_tienda: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {
            "dominio": "",
            "plataforma": "",
            "cantidad_urls_verificadas": 0,
            "ubicaciones_ean_detectadas": set(),
            "urls_muestra": [],
            "analisis_gemini": {},
            "_urls_vistas": set(),
        }
    )

    # Cargar datos de tiendas previas (incluyendo analisis_gemini si ya lo tenían)
    for dom_prev, t_prev in tiendas_previas_map.items():
        g = por_tienda[dom_prev]
        g["dominio"] = dom_prev
        g["plataforma"] = t_prev.get("plataforma", "")
        if t_prev.get("analisis_gemini"):
            g["analisis_gemini"] = t_prev.get("analisis_gemini")
        for ub in t_prev.get("ubicaciones_ean_detectadas", []):
            g["ubicaciones_ean_detectadas"].add(ub)
        for m in t_prev.get("urls_muestra", []):
            u_m = m.get("url")
            u_m_key = canonical_url_key(u_m or "") or u_m
            if u_m and u_m_key not in g["_urls_vistas"]:
                g["_urls_vistas"].add(u_m_key)
                g["urls_muestra"].append(m)

    # Mapear _html_raw y ean por URL verificada para análisis de Gemini
    html_raw_por_url = {item["url"]: item.get("_html_raw", "") for item in urls_verificadas}
    ean_por_url = {item["url"]: item.get("ean_buscado", "") for item in urls_verificadas}

    for item in urls_verificadas:
        raiz = item["dominio_raiz"]
        grupo = por_tienda[raiz]
        grupo["dominio"] = raiz
        if item.get("plataforma"):
            grupo["plataforma"] = item["plataforma"]
        for ub in item["ubicacion_ean"]:
            grupo["ubicaciones_ean_detectadas"].add(ub)
        item_url_key = canonical_url_key(item["url"]) or item["url"]
        if item_url_key not in grupo["_urls_vistas"]:
            grupo["_urls_vistas"].add(item_url_key)
            grupo["urls_muestra"].append({
                "url": item["url"],
                "ean": item["ean_buscado"],
                "eans_asociados": item.get("eans_asociados") or [item["ean_buscado"]],
                "producto": item["producto_referencia"],
                "rubro": item["rubro"],
                "ubicacion_ean": item["ubicacion_ean"],
                "evidencia_ean": item.get("evidencia_ean", {}),
                "tiene_precio_visible": item["tiene_precio_visible"],
            })

    # Limitar consultas Gemini para que la migración histórica no exceda cuota o timeout.
    try:
        gemini_max = max(1, min(int(os.getenv("GEMINI_MAX_STORES_PER_RUN", "20")), 50))
    except ValueError:
        gemini_max = 20
    gemini_used = 0
    domains_discovered_this_run = {item.get("dominio_raiz") for item in urls_verificadas}

    print(f"\n[Gemini] Analizando hasta {gemini_max} dominios por corrida...")
    ordered_stores = sorted(
        por_tienda.items(),
        key=lambda pair: (pair[0] not in domains_discovered_this_run, pair[0]),
    )
    for raiz, info in ordered_stores:
        cached = store_state_persisted.get(raiz, {})
        cached_status = cached.get("status") if isinstance(cached, dict) else None
        if cached_status in {"RETAIL", "NON_RETAIL"}:
            info["analisis_gemini"] = cached.get("analysis") or info.get("analisis_gemini") or {}
            continue
        retry_at = str(cached.get("retry_at") or "") if isinstance(cached, dict) else ""
        now_iso = datetime.now(timezone.utc).isoformat()
        if retry_at and retry_at > now_iso:
            info["analisis_gemini"] = cached.get("analysis") or info.get("analisis_gemini") or {}
            continue
        retry_due = bool(retry_at) and retry_at <= now_iso
        needs_analysis = not info.get("analisis_gemini") or (cached_status == "UNKNOWN" and retry_due)
        if not needs_analysis:
            continue
        if gemini_used >= gemini_max:
            # La clasificación queda UNKNOWN y se intentará en una próxima corrida.
            info["analisis_gemini"] = cached.get("analysis") or info.get("analisis_gemini") or {}
            continue
        gemini_used += 1

        html_raw_snippet = ""
        ean_usado = ""
        for sample in info["urls_muestra"]:
            sample_url = sample["url"]
            if sample_url in html_raw_por_url and html_raw_por_url[sample_url]:
                html_raw_snippet = html_raw_por_url[sample_url][:2_000_000]
                ean_usado = ean_por_url.get(sample_url, sample.get("ean", ""))
                break

        # Recuperación segura del HTML si no está disponible en memoria.
        if not html_raw_snippet and info["urls_muestra"]:
            sample = info["urls_muestra"][0]
            ean_usado = sample.get("ean", "")
            try:
                sample_response = get_con_redirecciones_seguras(sample["url"])
                if sample_response is not None:
                    try:
                        if sample_response.status_code == 200:
                            html_raw_snippet = sample_response.text[:2_000_000]
                    finally:
                        sample_response.close()
            except requests.RequestException as exc:
                print(f"[Gemini] No se pudo recuperar HTML de {raiz}: {type(exc).__name__}")

        if html_raw_snippet and ean_usado:
            print(f"[Gemini] Analizando {raiz} ({gemini_used}/{gemini_max})...")
            analysis = analizar_tienda_con_gemini(raiz, html_raw_snippet, ean_usado)
            info["analisis_gemini"] = analysis if analysis else {}
            time.sleep(1.0)
        else:
            info["analisis_gemini"] = {}
    # No comerciales se excluyen; errores o falta de HTML quedan como UNKNOWN.
    clasificaciones = {}
    store_state = dict(store_state_persisted)
    for raiz, info in por_tienda.items():
        analysis = info.get("analisis_gemini") or {}
        cached = store_state.get(raiz, {})
        status = cached.get("status") if isinstance(cached, dict) else None
        if status not in {"RETAIL", "NON_RETAIL"}:
            status = classify_store_analysis(analysis)
        clasificaciones[raiz] = status
        info["clasificacion_tienda"] = status
        preserved_analysis = analysis or (cached.get("analysis") if isinstance(cached, dict) else {}) or {}
        preserved_reason = (
            preserved_analysis.get("motivo_descarte", "")
            if isinstance(preserved_analysis, dict) else ""
        ) or (cached.get("reason", "") if isinstance(cached, dict) else "")
        old_retry_at = str(cached.get("retry_at") or "") if isinstance(cached, dict) else ""
        if status == "UNKNOWN":
            retry_at = old_retry_at if old_retry_at > datetime.now(timezone.utc).isoformat() else (
                datetime.now(timezone.utc) + timedelta(hours=12)
            ).isoformat()
        else:
            retry_at = None
        store_state[raiz] = {
            "status": status,
            "analysis": preserved_analysis,
            "reason": preserved_reason,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "retry_at": retry_at,
        }

    review_data = {}
    rejected_data = {}
    for filename, target in (("urls_en_revision.json", review_data), ("urls_descartadas.json", rejected_data)):
        if os.path.exists(filename):
            with open(filename, "r", encoding="utf-8") as f:
                old_data = json.load(f)
            records = old_data.get("urls", []) if isinstance(old_data, dict) else []
            for record in records:
                key = canonical_url_key(record.get("url", "")) or record.get("url", "")
                if key:
                    target[key] = record

    # Si una URL en revisión aparece con un EAN nuevo, guardar también esa relación.
    for record in urls_verificadas:
        key = canonical_url_key(record.get("url", "")) or record.get("url", "")
        if key in review_data:
            review_data[key] = merge_url_record(review_data[key], record)

    # Re-evaluar periódicamente las URLs en revisión. Así UNKNOWN no se vuelve
    # permanente ni provoca que el buscador descubra la misma URL en cada corrida.
    review_by_domain: Dict[str, List[Tuple[str, Dict[str, Any]]]] = defaultdict(list)
    for review_key, review_item in review_data.items():
        review_domain = str(review_item.get("dominio_raiz") or dominio_raiz(review_item.get("url", "")))
        if review_domain:
            review_by_domain[review_domain].append((review_key, review_item))

    for review_domain, review_items in review_by_domain.items():
        cached = store_state.get(review_domain, {})
        status = str(cached.get("status") or "UNKNOWN").upper()
        retry_at = str(cached.get("retry_at") or "")
        if status == "UNKNOWN" and (not retry_at or retry_at <= datetime.now(timezone.utc).isoformat()):
            if gemini_used >= gemini_max:
                cached["retry_at"] = (datetime.now(timezone.utc) + timedelta(hours=12)).isoformat()
                store_state[review_domain] = cached
                continue
            gemini_used += 1
            sample_html = ""
            sample_ean = ""
            for sample_record in [entry[1] for entry in review_items[:5]]:
                sample_ean = str(sample_record.get("ean_buscado") or sample_record.get("ean") or "")
                try:
                    sample_response = get_con_redirecciones_seguras(sample_record.get("url", ""))
                    if sample_response is not None:
                        try:
                            if sample_response.status_code == 200:
                                sample_html = sample_response.text[:2_000_000]
                        finally:
                            sample_response.close()
                except requests.RequestException as exc:
                    print(f"[Revision] No se pudo recuperar HTML de {review_domain}: {type(exc).__name__}")
                if sample_html:
                    break
            analysis = analizar_tienda_con_gemini(review_domain, sample_html, sample_ean) if sample_html and sample_ean else {};
            status = classify_store_analysis(analysis)
            cached = {
                "status": status,
                "analysis": analysis,
                "reason": analysis.get("motivo_descarte", "Sin evidencia concluyente") if isinstance(analysis, dict) else "Sin evidencia concluyente",
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "retry_at": (datetime.now(timezone.utc) + timedelta(hours=12)).isoformat() if status == "UNKNOWN" else None,
            }
            store_state[review_domain] = cached
            clasificaciones[review_domain] = status
            print(f"[Revision] {review_domain}: {status}")

        if status == "RETAIL":
            for review_key, review_item in review_items:
                promoted = dict(review_item)
                promoted.pop("clasificacion", None)
                promoted.pop("motivo_clasificacion", None)
                urls_previas_map[review_key] = promoted
                review_data.pop(review_key, None)
                group = por_tienda[review_domain]
                group["dominio"] = review_domain
                group["plataforma"] = promoted.get("plataforma") or group.get("plataforma", "")
                group["analisis_gemini"] = cached.get("analysis") or group.get("analisis_gemini", {})
                group["clasificacion_tienda"] = "RETAIL"
                sample_url = promoted.get("url", "")
                sample_url_key = canonical_url_key(sample_url) or sample_url
                if sample_url_key not in group["_urls_vistas"]:
                    group["_urls_vistas"].add(sample_url_key)
                    group["urls_muestra"].append({
                        "url": sample_url,
                        "ean": promoted.get("ean_buscado", ""),
                        "eans_asociados": promoted.get("eans_asociados") or [promoted.get("ean_buscado", "")],
                        "producto": promoted.get("producto_referencia", ""),
                        "rubro": promoted.get("rubro", ""),
                        "ubicacion_ean": promoted.get("ubicacion_ean", []),
                        "tiene_precio_visible": promoted.get("tiene_precio_visible", False),
                    })
                    group["ubicaciones_ean_detectadas"].update(promoted.get("ubicacion_ean") or [])
        elif status == "NON_RETAIL":
            for review_key, review_item in review_items:
                rejected = dict(review_item)
                rejected["clasificacion"] = "NON_RETAIL"
                rejected["motivo_clasificacion"] = cached.get("reason") or "Dominio no comercial"
                rejected_data[review_key] = rejected
                review_data.pop(review_key, None)

    new_url_keys = {canonical_url_key(item.get("url", "")) or item.get("url", "") for item in urls_verificadas}
    for key, item in list(urls_previas_map.items()):
        domain = item.get("dominio_raiz") or dominio_raiz(item.get("url", ""))
        cached_domain_state = store_state.get(domain, {})
        status = clasificaciones.get(
            domain,
            str(cached_domain_state.get("status") or "UNKNOWN").upper()
            if isinstance(cached_domain_state, dict) else "UNKNOWN",
        )
        if status == "NON_RETAIL":
            rejected = {key: value for key, value in item.items() if key != "_html_raw"}
            rejected["clasificacion"] = "NON_RETAIL"
            rejected["motivo_clasificacion"] = (por_tienda.get(domain, {}).get("analisis_gemini") or {}).get("motivo_descarte", "Dominio no comercial")
            rejected_data[key] = rejected
            urls_previas_map.pop(key, None)
        elif status == "UNKNOWN":
            review = {key: value for key, value in item.items() if key != "_html_raw"}
            review["clasificacion"] = "UNKNOWN"
            review["motivo_clasificacion"] = "Clasificación comercial no concluyente; pendiente de reintento"
            review_data[key] = review
            urls_previas_map.pop(key, None)
        elif status == "RETAIL":
            review_data.pop(key, None)
            rejected_data.pop(key, None)

    retained_keys = set(urls_previas_map.keys())
    for domain, info in list(por_tienda.items()):
        info["urls_muestra"] = [
            sample for sample in info["urls_muestra"]
            if (canonical_url_key(sample.get("url", "")) or sample.get("url", "")) in retained_keys
        ]
        info["cantidad_urls_verificadas"] = len(info["urls_muestra"])
        if not info["urls_muestra"]:
            por_tienda.pop(domain, None)

    tiendas_ordenadas = []
    for raiz, info in por_tienda.items():
        info.pop("_urls_vistas", None)
        info["ubicaciones_ean_detectadas"] = sorted(info["ubicaciones_ean_detectadas"])
        info["cantidad_urls_verificadas"] = len(info["urls_muestra"])
        tiendas_ordenadas.append(info)

    tiendas_ordenadas.sort(key=lambda x: x["cantidad_urls_verificadas"], reverse=True)

    # La lista final debe reflejar las promociones, revisiones y descartes aplicados arriba.
    todas_urls_combinadas = list(urls_previas_map.values())

    # Limpiar clave interna _html_raw de todas_las_urls_verificadas antes de guardar
    for u_item in todas_urls_combinadas:
        u_item.pop("_html_raw", None)

    salida = {
        "schema_version": 2,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "total_eans_buscados": len(estado_eans),
        "total_urls_candidatas_visitadas": total_candidatas_previas + len(urls_candidatas),
        "total_urls_con_ean_verificado": len(todas_urls_combinadas),
        "total_tiendas_distintas": len(tiendas_ordenadas),
        "total_urls_en_revision": len(review_data),
        "total_urls_descartadas": len(rejected_data),
        "tiendas_agrupadas": tiendas_ordenadas,
        "todas_las_urls_verificadas": todas_urls_combinadas,
    }

    guardar_atomico_texto(OUTPUT_JSON, json.dumps(salida, ensure_ascii=False, indent=2))
    guardar_atomico_texto(
        OUTPUT_TXT,
        "\n".join(sorted({u["url"] for u in todas_urls_combinadas if u.get("url")})) + ("\n" if todas_urls_combinadas else ""),
    )
    atomic_write_json("urls_en_revision.json", {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "total": len(review_data),
        "urls": list(review_data.values()),
    })
    atomic_write_json("urls_descartadas.json", {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "total": len(rejected_data),
        "urls": list(rejected_data.values()),
    })
    atomic_write_json("store_classification_state.json", store_state)
    atomic_write_json("ean_processing_state.json", estado_eans)

    # Telegram informa sólo URLs que superaron la clasificación de tienda real.
    urls_verificadas = [
        item for item in urls_verificadas
        if (
            (canonical_url_key(item.get("url", "")) or item.get("url", "")) in urls_previas_map
            and (canonical_url_key(item.get("url", "")) or item.get("url", "")) not in legacy_url_keys
        )
    ]

    print("\n" + "=" * 82)
    print(
        f"NUEVAS EN ESTA CORRIDA: {len(urls_verificadas)} | "
        f"TOTAL ACUMULADO EN JSON: {len(todas_urls_combinadas)} URLs en {len(tiendas_ordenadas)} tiendas"
    )
    for t in tiendas_ordenadas[:25]:
        print(
            f" - {t['dominio']} | Plataforma: {t['plataforma']} | "
            f"URLs con EAN: {t['cantidad_urls_verificadas']} | Dónde: {', '.join(t['ubicaciones_ean_detectadas'])}"
        )
    print(f"\nArchivos actualizados de forma atómica y acumulativa:\n - {OUTPUT_JSON}\n - {OUTPUT_TXT}")
    print("=" * 82)

    if len(urls_verificadas) > 0:
        bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        if bot_token and chat_id:
            print("\n[Telegram] Enviando notificación de nuevas URLs...")
            enviar_notificacion_telegram(
                token=bot_token,
                chat_id=chat_id,
                nuevas_count=len(urls_verificadas),
                total_urls=len(todas_urls_combinadas),
                total_tiendas=len(tiendas_ordenadas),
                urls_verificadas=urls_verificadas,
                tiendas_ordenadas=tiendas_ordenadas,
            )
        else:
            print("\n[Telegram Aviso] Se encontraron URLs nuevas pero TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID no están configurados.")


if __name__ == "__main__":
    main()
