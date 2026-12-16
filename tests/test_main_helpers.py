import unittest
from unittest.mock import Mock, patch

from main_extractor import (
    dominio_raiz,
    es_url_candidata_valida,
    extraer_dominio,
    get_con_redirecciones_seguras,
    host_publico_para_fetch,
    limpiar_url,
)


class MainUrlHelperTests(unittest.TestCase):
    def test_cleaner_keeps_functional_query_and_custom_port(self):
        value = "http://www.shop.com.ar:8080/product?id=42&utm_source=mail&variant=red#details"
        self.assertEqual(
            limpiar_url(value),
            "http://www.shop.com.ar:8080/product?id=42&variant=red",
        )

    def test_hostname_extraction_ignores_port(self):
        self.assertEqual(
            extraer_dominio("https://shop.com.ar:8443/product/1"),
            "shop.com.ar",
        )

    def test_root_domain_groups_multilevel_suffixes(self):
        self.assertEqual(dominio_raiz("cordoba.dipa.ar"), "dipa.ar")
        self.assertEqual(dominio_raiz("www.store.co.uk"), "store.co.uk")
        self.assertEqual(dominio_raiz("www.store.com.ar"), "store.com.ar")

    def test_barcode_reference_sites_are_not_candidates(self):
        self.assertFalse(
            es_url_candidata_valida(
                "https://digit-eyes.com/upcCode/7790000000000.html",
                set(),
            )
        )
        self.assertFalse(
            es_url_candidata_valida(
                "https://barcode-list.com/barcode/EN/7790000000000",
                set(),
            )
        )

    def test_known_store_domain_can_be_excluded(self):
        self.assertFalse(
            es_url_candidata_valida(
                "https://shop.com.ar/product/123",
                {"shop.com.ar"},
            )
        )

    def test_product_detail_on_valid_domain_is_candidate(self):
        self.assertTrue(
            es_url_candidata_valida(
                "https://shop.com.ar/product/item-123",
                set(),
            )
        )

    def test_private_hosts_are_blocked(self):
        self.assertFalse(host_publico_para_fetch("127.0.0.1"))
        self.assertFalse(host_publico_para_fetch("localhost"))
        self.assertFalse(host_publico_para_fetch("10.0.0.10"))

    @patch("main_extractor.socket.getaddrinfo")
    def test_public_dns_resolution_is_allowed(self, mock_dns):
        mock_dns.return_value = [(2, 1, 6, "", ("93.184.216.34", 443))]
        self.assertTrue(host_publico_para_fetch("shop.example"))

    @patch("main_extractor.socket.getaddrinfo")
    def test_private_dns_resolution_is_blocked(self, mock_dns):
        mock_dns.return_value = [(2, 1, 6, "", ("10.0.0.10", 443))]
        self.assertFalse(host_publico_para_fetch("evil.example"))

    @patch("main_extractor.socket.getaddrinfo")
    @patch("main_extractor.requests.get")
    def test_redirect_to_private_ip_is_blocked(self, mock_get, mock_dns):
        mock_dns.return_value = [(2, 1, 6, "", ("93.184.216.34", 443))]
        response = Mock()
        response.status_code = 302
        response.headers = {"Location": "http://127.0.0.1/admin"}
        response.close = Mock()
        mock_get.return_value = response

        result = get_con_redirecciones_seguras("https://public.example.com/product/1")

        self.assertIsNone(result)
        mock_get.assert_called_once()
        response.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
