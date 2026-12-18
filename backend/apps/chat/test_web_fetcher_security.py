"""U-5 网页抓取 SSRF 防护回归测试（纯本地，不触网）。"""
from unittest.mock import patch

from django.test import SimpleTestCase

from utils.web_fetcher import _is_blocked_ip, fetch_page, validate_target_url


class WebFetcherSecurityTests(SimpleTestCase):
    def test_ipv4_mapped_ipv6_blocked(self):
        for ip in (
            '::ffff:127.0.0.1',
            '::ffff:169.254.169.254',
            '::ffff:10.0.0.5',
            '::ffff:192.168.1.1',
            '::ffff:172.16.0.1',
        ):
            self.assertTrue(_is_blocked_ip(ip), ip)

    def test_public_ip_allowed(self):
        self.assertFalse(_is_blocked_ip('8.8.8.8'))
        self.assertFalse(_is_blocked_ip('1.1.1.1'))

    def test_literal_mapped_ip_rejected_without_dns(self):
        with patch('utils.web_fetcher.socket.getaddrinfo') as mock_dns:
            ok, _reason = validate_target_url('http://[::ffff:169.254.169.254]/latest/meta-data/')
            self.assertFalse(ok)
            mock_dns.assert_not_called()

    def test_nonstandard_port_rejected(self):
        ok, reason = validate_target_url('http://example.com:8080/')
        self.assertFalse(ok)
        self.assertIn('80/443', reason)

    @patch('utils.web_fetcher.socket.getaddrinfo')
    def test_domain_resolving_to_mapped_ip_blocked(self, mock_dns):
        mock_dns.return_value = [
            (10, 1, 6, '', ('::ffff:127.0.0.1', 0, 0, 0)),
        ]
        ok, reason = validate_target_url('http://example.com/')
        self.assertFalse(ok)
        self.assertIn('禁止访问', reason)

    @patch('utils.web_fetcher.socket.getaddrinfo', return_value=[(2, 1, 6, '', ('8.8.8.8', 0))])
    @patch('utils.web_fetcher._request_once')
    def test_redirect_to_internal_blocked(self, mock_request, _mock_dns):
        class FakeResp:
            status_code = 302
            headers = {'Location': 'http://127.0.0.1/admin/'}
            encoding = 'utf-8'
            apparent_encoding = 'utf-8'

            def raise_for_status(self):
                return None

        mock_request.return_value = FakeResp()
        self.assertIsNone(fetch_page('http://example.com/'))
        self.assertEqual(mock_request.call_count, 1)
