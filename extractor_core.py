"""Pure helpers for the EAN URL extractor. No network or service dependencies."""
from __future__ import annotations

import json
import re
from html import unescape
from typing import Any, Dict, Iterable, List, Mapping, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


TRACKING_KEYS = {
    "gclid", "dclid", "fbclid", "gbraid", "wbraid", "msclkid",
    "srsltid", "yclid", "mc_cid", "mc_eid", "_ga", "_gl",
}
IDENTIFIER_KEYS = {
    "gtin", "gtin8", "gtin12", "gtin13", "gtin14", "ean", "barcode",
    "sku", "mpn", "productid", "product_id", "productidentifier", "identifier", "retailer_item_id",
}
PRODUCT_TYPES = {"product", "individualproduct", "productmodel"}
MULTI_LABEL_SUFFIXES = {
    "com.ar", "net.ar", "org.ar", "gov.ar", "gob.ar", "edu.ar",
    "com.br", "net.br", "org.br", "gov.br", "edu.br",
    "com.uy", "com.py", "com.cl", "com.mx", "com.co", "com.pe",
    "com.ec", "com.bo", "com.ve", "com.gt", "com.pa", "com.do",
    "co.uk", "org.uk", "ac.uk", "gov.uk", "com.au", "net.au",
    "org.au", "co.nz", "com.tr", "com.cn", "com.hk", "co.jp",
}


def _digits(value: Any) -> str:
    return re.sub(r"\D", "", str(value or ""))


def is_valid_ean13(value: Any) -> bool:
    digits = _digits(value)
    if len(digits) != 13:
        return False
    checksum = (10 - sum(int(digits[i]) * (1 if i % 2 == 0 else 3) for i in range(12)) % 10) % 10
    return checksum == int(digits[-1])


def canonical_url_key(url: str) -> str:
    """Canonical comparison key; preserves functional query parameters."""
    try:
        parts = urlsplit(unescape(str(url or "").strip()))
        scheme = (parts.scheme or "https").lower()
        if scheme not in {"http", "https"} or not parts.hostname:
            return ""
        host = parts.hostname.lower().rstrip(".")
        if host.startswith("www."):
            host = host[4:]
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            return ""
        port = parts.port
        netloc = host
        if port and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
            netloc = f"{host}:{port}"
        path = parts.path or "/"
        # URL paths are case-sensitive; only normalize repeated terminal slashes.
        if path != "/":
            path = path.rstrip("/")
        pairs = []
        for key, value in parse_qsl(parts.query, keep_blank_values=True):
            key_l = key.lower()
            if key_l.startswith("utm_") or key_l in TRACKING_KEYS:
                continue
            pairs.append((key, value))
        pairs.sort(key=lambda item: (item[0].lower(), item[1]))
        query = urlencode(pairs, doseq=True)
        # Scheme does not distinguish a resource after HTTP->HTTPS canonical redirects.
        return urlunsplit(("https", netloc, path, query, ""))
    except (TypeError, ValueError):
        return ""


def root_domain(host_or_url: str) -> str:
    raw = str(host_or_url or "").strip().lower()
    if "://" in raw:
        raw = urlsplit(raw).hostname or ""
    else:
        raw = raw.split("/", 1)[0].split(":", 1)[0]
    host = raw.rstrip(".").removeprefix("www.")
    if not host:
        return ""
    labels = host.split(".")
    if len(labels) <= 2:
        return host
    suffix2 = ".".join(labels[-2:])
    if suffix2 in MULTI_LABEL_SUFFIXES and len(labels) >= 3:
        return ".".join(labels[-3:])
    return suffix2


def _identifier_matches(node: Any, ean: str) -> bool:
    if isinstance(node, list):
        return any(_identifier_matches(item, ean) for item in node)
    if not isinstance(node, dict):
        return False
    for key, value in node.items():
        key_l = re.sub(r"[^a-z0-9_]", "", str(key).lower())
        if key_l in IDENTIFIER_KEYS:
            if isinstance(value, (dict, list)):
                candidates = json.dumps(value, ensure_ascii=False)
                if ean in _digits(candidates):
                    return True
            elif _digits(value) == ean:
                return True
        if isinstance(value, (dict, list)) and _identifier_matches(value, ean):
            return True
    return False


def _walk_json(value: Any) -> Iterable[Any]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_json(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_json(child)


def _is_product_node(node: Mapping[str, Any]) -> bool:
    raw_type = node.get("@type", "")
    values = raw_type if isinstance(raw_type, list) else [raw_type]
    return any(str(value).split("/")[-1].lower() in PRODUCT_TYPES for value in values)


def _walk_product_nodes_outside_itemlist(value: Any, inside_itemlist: bool = False) -> Iterable[Mapping[str, Any]]:
    """Yield Product nodes that are not merely products nested in an ItemList."""
    if isinstance(value, dict):
        raw_type = value.get("@type", "")
        values = raw_type if isinstance(raw_type, list) else [raw_type]
        is_item_list = any(
            str(item).split("/")[-1].lower() == "itemlist" for item in values
        )
        nested_context = inside_itemlist or is_item_list
        if _is_product_node(value) and not nested_context:
            yield value
        for child in value.values():
            yield from _walk_product_nodes_outside_itemlist(child, nested_context)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_product_nodes_outside_itemlist(child, inside_itemlist)


def _parse_attributes(tag: str) -> Dict[str, str]:
    attrs = {}
    for match in re.finditer(r"""([:\w-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", tag):
        attrs[match.group(1).lower()] = next((v for v in match.groups()[1:] if v is not None), "")
    return attrs


def product_ean_evidence(html_raw: str, ean: str, url: str = "") -> Dict[str, Any]:
    """Accept only product identifiers or EAN visible in a credible product detail page."""
    ean = _digits(ean)
    if len(ean) != 13 or not html_raw:
        return {"valid": False, "locations": [], "confidence": "none", "method": "none"}

    locations: List[str] = []
    product_schema_count = 0
    item_list_schema_present = False
    scripts = re.findall(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html_raw, flags=re.DOTALL | re.IGNORECASE,
    )
    for block in scripts:
        try:
            parsed = json.loads(block.strip())
        except (ValueError, TypeError):
            continue
        for node in _walk_json(parsed):
            raw_type = node.get("@type", "") if isinstance(node, dict) else ""
            types = raw_type if isinstance(raw_type, list) else [raw_type]
            if any(str(value).split("/")[-1].lower() == "itemlist" for value in types):
                item_list_schema_present = True
        product_nodes = list(_walk_product_nodes_outside_itemlist(parsed))
        product_schema_count += len(product_nodes)
        for node in product_nodes:
            if _identifier_matches(node, ean):
                locations.append("JSON-LD Product identifier")
                break
        if "JSON-LD Product identifier" in locations:
            break

    if locations and product_schema_count == 1 and not item_list_schema_present:
        return {"valid": True, "locations": locations, "confidence": "high", "method": "structured_product_identifier"}

    # A Product identifier found inside an ItemList is not a product-page identifier.
    # Do not let that rejected evidence leak into the following meta-tag branch.
    locations = []
    meta_tags = re.findall(r"<meta\b[^>]*>", html_raw, flags=re.IGNORECASE)
    for tag in meta_tags:
        attrs = _parse_attributes(tag)
        label = " ".join((attrs.get("itemprop", ""), attrs.get("property", ""), attrs.get("name", ""))).lower()
        value = _digits(attrs.get("content", ""))
        if value == ean and (not item_list_schema_present or product_schema_count == 1) and any(token in label for token in ("gtin", "ean", "barcode", "sku", "retailer_item_id", "product_id")):
            locations.append("Product identifier meta tag")
            break
    if locations:
        return {"valid": True, "locations": locations, "confidence": "high", "method": "product_meta_identifier"}

    without_scripts = re.sub(
        r"<(script|style|noscript)[^>]*>.*?</\1>", " ",
        html_raw, flags=re.DOTALL | re.IGNORECASE,
    )
    visible = unescape(re.sub(r"<[^>]+>", " ", without_scripts))
    if ean not in visible:
        return {"valid": False, "locations": [], "confidence": "none", "method": "not_visible"}

    path = urlsplit(url).path.lower()
    product_path = bool(re.search(r"/(p|product|producto|productos|item|articulo|shop)/|\.html?$", path))
    html_lower = html_raw.lower()
    has_product_marker = (
        product_schema_count == 1
        or ('property="og:type" content="product"' in html_lower and not item_list_schema_present)
        or "product:price" in html_lower
        or "add to cart" in html_lower
        or "agregar al carrito" in html_lower
        or "añadir al carrito" in html_lower
        or "comprar ahora" in html_lower
    ) and (not item_list_schema_present or product_schema_count == 1)
    has_price = bool(re.search(r"\$\s*\d[\d\.,]*", html_raw)) or '"price"' in html_lower
    if product_path and has_product_marker and has_price:
        return {
            "valid": True,
            "locations": ["Visible EAN in product detail page"],
            "confidence": "medium",
            "method": "product_page_visible_ean",
        }

    return {
        "valid": False,
        "locations": ["EAN only in non-product page context"],
        "confidence": "low",
        "method": "weak_html_occurrence",
    }


def classify_store_analysis(analysis: Optional[Mapping[str, Any]]) -> str:
    """Return RETAIL, NON_RETAIL or UNKNOWN; transient failures are never negative."""
    if not isinstance(analysis, Mapping) or not analysis:
        return "UNKNOWN"
    reason = str(analysis.get("motivo_descarte") or analysis.get("reason") or "").strip().lower()
    if any(term in reason for term in (
        "fallo o timeout", "sin html disponible", "quota", "timeout", "no se pudo analizar",
        "error de conexión", "error de conexion",
    )):
        return "UNKNOWN"
    if analysis.get("es_tienda_real") is True:
        return "RETAIL"
    if analysis.get("es_tienda_real") is False:
        explicit_non_retail = (
            "comparador", "agregador", "base de datos", "directorio", "barcode",
            "no es una tienda", "no una tienda", "no es tienda", "no vende", "no realiza ventas",
            "no permite la compra", "no venta directa", "no vende directamente",
            "not a store", "not a retailer", "not transactional", "non-retail",
            "catálogo informativo", "catalogo informativo", "enlaces de afiliados",
            "herramienta interna", "sitio informativo", "motor de búsqueda informativo",
            "motor de busqueda informativo", "mantenimiento",
        )
        if any(term in reason for term in explicit_non_retail):
            return "NON_RETAIL"
    return "UNKNOWN"


def should_process_ean(state: Optional[Mapping[str, Any]], now_iso: str) -> bool:
    """Completed EANs are skipped; retryable outcomes are eligible after retry_at."""
    if not isinstance(state, Mapping):
        return True
    status = str(state.get("status") or "").upper()
    if status == "PROCESSED":
        return False
    retry_at = str(state.get("retry_at") or "")
    if retry_at:
        return retry_at <= now_iso
    return True


def merge_url_record(existing: Dict[str, Any], incoming: Mapping[str, Any]) -> Dict[str, Any]:
    """Merge a second EAN relationship without duplicating the URL record."""
    record = dict(existing)
    primary = str(record.get("ean_buscado") or "")
    incoming_ean = str(incoming.get("ean_buscado") or "")
    related = record.get("eans_asociados") or ([primary] if primary else [])
    related = list(dict.fromkeys(str(value) for value in related if value))
    if incoming_ean and incoming_ean not in related:
        related.append(incoming_ean)
    incoming_related = incoming.get("eans_asociados") or []
    for value in incoming_related:
        value = str(value)
        if value and value not in related:
            related.append(value)
    record["eans_asociados"] = related

    relations = list(record.get("relaciones_ean") or [])
    known_relation_eans = {str(x.get("ean")) for x in relations if isinstance(x, dict)}
    for relation in incoming.get("relaciones_ean") or []:
        if isinstance(relation, dict) and str(relation.get("ean")) not in known_relation_eans:
            relations.append(relation)
            known_relation_eans.add(str(relation.get("ean")))
    if relations:
        record["relaciones_ean"] = relations
    evidence = dict(record.get("evidencia_ean") or {})
    evidence.update(incoming.get("evidencia_ean") or {})
    if evidence:
        record["evidencia_ean"] = evidence
    return record
