import unittest

from extractor_core import (
    canonical_url_key,
    classify_store_analysis,
    is_valid_ean13,
    merge_url_record,
    product_ean_evidence,
    root_domain,
    should_process_ean,
)


EAN = "4006381333931"


class EanChecksumTests(unittest.TestCase):
    def test_valid_ean13(self):
        self.assertTrue(is_valid_ean13("4006381333931"))

    def test_invalid_ean13_checksum(self):
        self.assertFalse(is_valid_ean13("4006381333932"))

    def test_invalid_ean13_length(self):
        self.assertFalse(is_valid_ean13("400638133393"))


class CanonicalUrlTests(unittest.TestCase):
    def test_tracking_fragment_and_www_are_normalized(self):
        self.assertEqual(
            canonical_url_key("http://www.shop.com.ar/product/1?utm_source=x&variant=red#details"),
            canonical_url_key("https://shop.com.ar/product/1?variant=red"),
        )

    def test_functional_query_parameters_are_preserved(self):
        self.assertNotEqual(
            canonical_url_key("https://shop.com.ar/product?id=1"),
            canonical_url_key("https://shop.com.ar/product?id=2"),
        )

    def test_subdomains_are_grouped_under_public_suffix(self):
        self.assertEqual(root_domain("cordoba.dipa.ar"), "dipa.ar")
        self.assertEqual(root_domain("www.store.co.uk"), "store.co.uk")
        self.assertEqual(root_domain("www.store.com.ar"), "store.com.ar")


class ProductEvidenceTests(unittest.TestCase):
    def test_jsonld_product_gtin_is_high_confidence(self):
        page = f"""
        <html><script type="application/ld+json">
        {{"@context":"https://schema.org","@type":"Product",
          "name":"Producto de prueba","gtin13":"{EAN}"}}
        </script></html>
        """
        result = product_ean_evidence(page, EAN, "https://shop.com.ar/product/item")
        self.assertTrue(result["valid"])
        self.assertEqual(result["confidence"], "high")

    def test_visible_ean_from_related_itemlist_is_not_primary_product(self):
        page = f"""
        <html><head><meta property="og:type" content="product"></head>
        <script type="application/ld+json">
        {{
          "@context":"https://schema.org",
          "@graph":[
            {{"@type":"Product","name":"Producto principal","sku":"SKU-123"}},
            {{"@type":"ItemList","itemListElement":[
              {{"@type":"Product","name":"Producto relacionado","gtin13":"{EAN}"}}
            ]}}
          ]
        }}
        </script>
        <body><h1>Producto principal</h1><p>Relacionado: {EAN}</p>
        <div>$ 100</div><button>Agregar al carrito</button></body></html>
        """
        result = product_ean_evidence(page, EAN, "https://shop.com.ar/product/principal")
        self.assertFalse(result["valid"])

    def test_primary_product_schema_survives_unrelated_itemlist(self):
        page = f"""
        <html><script type="application/ld+json">
        {{
          "@context":"https://schema.org",
          "@graph":[
            {{"@type":"Product","name":"Producto principal","gtin13":"{EAN}"}},
            {{"@type":"ItemList","itemListElement":[
              {{"@type":"Product","name":"Relacionado","gtin13":"1111111111111"}}
            ]}}
          ]
        }}
        </script></html>
        """
        result = product_ean_evidence(page, EAN, "https://shop.com.ar/product/item")
        self.assertTrue(result["valid"])
        self.assertEqual(result["confidence"], "high")

    def test_ean_only_in_javascript_is_rejected(self):
        page = f"<html><script>window.analyticsCode='{EAN}';</script><body>Catálogo</body></html>"
        result = product_ean_evidence(page, EAN, "https://shop.com.ar/product/item")
        self.assertFalse(result["valid"])

    def test_ean_on_search_page_is_rejected(self):
        page = f"<html><body>Resultados para {EAN} <span>$ 100</span></body></html>"
        result = product_ean_evidence(page, EAN, "https://shop.com.ar/search?q=ean")
        self.assertFalse(result["valid"])

    def test_single_product_inside_itemlist_is_rejected(self):
        page = f"""
        <html><script type="application/ld+json">
        {{"@type":"ItemList","itemListElement":[{{"@type":"Product","gtin13":"{EAN}"}}]}}
        </script><body>Producto {EAN} $ 100 <button>Agregar al carrito</button></body></html>
        """
        result = product_ean_evidence(page, EAN, "https://shop.com.ar/productos/categoria")
        self.assertFalse(result["valid"])

    def test_product_path_requires_product_marker_and_price(self):
        page = f"""
        <html><head><meta property="og:type" content="product"></head>
        <body><h1>Producto</h1><p>EAN: {EAN}</p><div>$ 100</div>
        <button>Agregar al carrito</button></body></html>
        """
        result = product_ean_evidence(page, EAN, "https://shop.com.ar/product/item")
        self.assertTrue(result["valid"])
        self.assertEqual(result["confidence"], "medium")

    def test_category_with_many_product_schemas_is_not_accepted_by_visible_text(self):
        page = f"""
        <html><script type="application/ld+json">
        [{{"@type":"Product","gtin13":"1111111111111"}},
         {{"@type":"Product","gtin13":"2222222222222"}}]
        </script><body>Producto listado {EAN} $ 100</body></html>
        """
        result = product_ean_evidence(page, EAN, "https://shop.com.ar/productos/categoria")
        self.assertFalse(result["valid"])


class StoreAndStateTests(unittest.TestCase):
    def test_comparator_is_non_retail(self):
        self.assertEqual(
            classify_store_analysis({
                "es_tienda_real": False,
                "motivo_descarte": "Comparador de precios y agregador de ofertas.",
            }),
            "NON_RETAIL",
        )

    def test_gemini_timeout_is_unknown_not_non_retail(self):
        self.assertEqual(
            classify_store_analysis({
                "es_tienda_real": False,
                "motivo_descarte": "Fallo o timeout en análisis Gemini",
            }),
            "UNKNOWN",
        )

    def test_positive_retail_classification(self):
        self.assertEqual(
            classify_store_analysis({"es_tienda_real": True, "motivo_descarte": ""}),
            "RETAIL",
        )

    def test_processed_ean_is_not_selected_again(self):
        self.assertFalse(should_process_ean({"status": "PROCESSED"}, "2026-12-16T00:00:00+00:00"))

    def test_retry_is_respected(self):
        state = {"status": "NO_RESULTS", "retry_at": "2026-12-17T00:00:00+00:00"}
        self.assertFalse(should_process_ean(state, "2026-12-16T00:00:00+00:00"))
        self.assertTrue(should_process_ean(state, "2026-12-18T00:00:00+00:00"))

    def test_same_canonical_url_keeps_multiple_ean_relationships(self):
        merged = merge_url_record(
            {"ean_buscado": "1111111111111", "eans_asociados": ["1111111111111"]},
            {"ean_buscado": "2222222222222", "eans_asociados": ["2222222222222"]},
        )
        self.assertEqual(set(merged["eans_asociados"]), {"1111111111111", "2222222222222"})


if __name__ == "__main__":
    unittest.main()
