"""Offline tests for the AI morning brief: sources, selection, archive and drafts."""
import gzip
import hashlib
import http.client
import json
import socket
import ssl
import unittest
import urllib.error
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from paperdesk import desk, figures, model_config, morning, morning_sources, wechat
from paperdesk.__main__ import action
from tests import test_paperdesk as ui

DAY = datetime(2026, 12, 18, 20, 0, tzinfo=desk.CST)
PNG = figures.PNG + b'0' * 24


class MorningTests(unittest.TestCase):
    setUp = ui.DeskTests.setUp

    def item(self, n=1, **overrides):
        values = {
            'title': f'论文 {n}：可靠研究',
            'url': f'https://example.com/paper-{n}',
            'source': '测试来源',
            'source_type': 'paper',
            'published_at': DAY.isoformat(),
            'summary': f'论文 {n} 报告结果 {n}。',
        }
        values.update(overrides)
        return morning_sources.candidate(**values)

    def generate(self, items, *, now=DAY, config=None, cover_bytes=PNG):
        cfg = config or morning.normalize_config({'delivery': 'local'})
        with patch('paperdesk.morning.sources.collect',
                   return_value=(list(items), [], {'test': len(items)})), \
             patch('paperdesk.morning.cover.render_morning', return_value=cover_bytes), \
             patch('paperdesk.morning.model_config.complete', side_effect=ValueError('offline')):
            return morning._generate(self.d, cfg, now, run_id='test')

    def configure_wechat(self):
        self.d.settings.update(appid='wx-example', secret='secret-test', network='direct')
        desk.store(self.d.base / 'secret-test', b'secret-value')
        self.d.save()

    def fake_client(self):
        fake = Mock()
        fake.auth.return_value = 'token'
        fake.cover.return_value = 'cover-media'
        fake.draft.return_value = 'draft-receipt'
        fake.upload_image.return_value = 'https://mmbiz.qpic.cn/mmbiz_png/test/0'
        fake.submit.side_effect = AssertionError('must not submit')
        return fake

    def test_config_normalize_validate_and_revision(self):
        defaults = morning.normalize_config({
            'schedule': '99:99', 'window_hours': 0, 'max_items': 31,
            'delivery': 'publish', 'sources': {'arxiv': 'yes', 'unknown': True},
        })
        self.assertEqual(defaults['schedule'], '07:00')
        self.assertEqual(defaults['window_hours'], 24)
        self.assertEqual(defaults['max_items'], 15)
        self.assertEqual(defaults['delivery'], 'local')
        self.assertTrue(defaults['sources']['arxiv'])
        self.assertNotIn('unknown', defaults['sources'])

        bad_payloads = (
            {'schedule': '7:00'},
            {'window_hours': 169},
            {'max_items': 31},
            {'delivery': 'publish'},
            {'sources': {'unknown': True}},
            {'sources': {'arxiv': 'yes'}},
            {'custom_rss': ['http://example.com/feed.xml']},
            {'custom_rss': ['https://127.0.0.1/feed.xml']},
            {'wechat_rss': ['https://user:pass@example.com/feed.xml']},
            {'wechat_rss': ['https://example.com:8443/feed.xml']},
        )
        for payload in bad_payloads:
            with self.assertRaises(ValueError):
                morning.validate_config(payload)

        good = morning.validate_config({
            'enabled': True, 'schedule': '08:30', 'window_hours': 12,
            'max_items': 5, 'delivery': 'draft',
            'sources': {'arxiv': False, 'official': False, 'custom': True},
            'custom_rss': ['https://example.com/feed.xml'],
            'wechat_rss': ['https://example.com/wx.xml'],
        })
        self.assertEqual(good['schedule'], '08:30')
        self.assertFalse(good['sources']['arxiv'])
        self.assertEqual(good['custom_rss'], ['https://example.com/feed.xml'])

        current = self.d.settings['morning_revision']
        with self.assertRaises(ValueError):
            morning.configure(self.d, {'revision': '0' * 64, 'schedule': '08:00'})
        updated = morning.configure(self.d, {
            'revision': current, 'enabled': True, 'schedule': '08:30',
            'window_hours': 12, 'max_items': 5, 'delivery': 'draft',
            'sources': {'arxiv': False, 'official': False, 'custom': True},
            'custom_rss': ['https://example.com/feed.xml'],
        })
        self.assertEqual(updated['schedule'], '08:30')
        self.assertNotEqual(self.d.settings['morning_revision'], current)

    def test_configure_persists_source_network_settings_and_rejects_invalid(self):
        current = self.d.settings['morning_revision']
        updated = morning.configure(self.d, {
            'revision': current,
            'network': 'direct',
            'proxy_url': 'http://127.0.0.1:7897',
        })
        self.assertEqual(updated['network'], 'direct')
        self.assertEqual(updated['proxy_url'], 'http://127.0.0.1:7897')
        self.assertEqual(self.d.settings['morning']['network'], 'direct')
        self.assertEqual(self.d.settings['morning']['proxy_url'], 'http://127.0.0.1:7897')

        revision = self.d.settings['morning_revision']
        for payload in (
            {'network': 'socks5'},
            {'network': 'SYSTEM'},
            {'proxy_url': 'ftp://127.0.0.1:7897'},
            {'proxy_url': 'http://user:pass@127.0.0.1:7897'},
            {'proxy_url': 'http://'},
        ):
            with self.assertRaises(ValueError):
                morning.configure(self.d, {'revision': revision, **payload})

    def test_source_url_security_and_dns_resolution(self):
        for bad in (
            'http://example.com/feed', 'https://localhost/feed',
            'https://127.0.0.1/feed', 'https://[::1]/feed',
            'https://10.0.0.1/feed', 'https://169.254.169.254/feed',
            'https://user:pass@example.com/feed', 'https://example.com:8443/feed',
            'javascript:alert(1)',
        ):
            with self.assertRaises(ValueError):
                morning_sources.validate_url(bad)
        self.assertEqual(morning_sources.validate_url('https://example.com/feed'),
                         'https://example.com/feed')
        self.assertEqual(morning_sources.safe_link('javascript:alert(1)'), '')
        self.assertEqual(morning_sources.safe_link('http://127.0.0.1/a'), '')
        self.assertEqual(morning_sources.safe_link('https://example.com/a'),
                         'https://example.com/a')
        self.assertEqual(wechat.public_source_url('https://example.com/a?x=1&amp;y=2'),
                         'https://example.com/a?x=1&y=2')
        self.assertEqual(wechat.public_source_url('//example.com/a'), 'https://example.com/a')
        for bad in (
            'javascript:alert(1)', 'file:///tmp/a', 'https://localhost/a',
            'https://127.0.0.1/a', 'https://user:pass@example.com/a',
            'https://example.com/a?access_token=secret',
            'https://example.com/a?X-Amz-Signature=secret',
            'https://example.com/' + 'a' * 1100,
        ):
            self.assertEqual(wechat.public_source_url(bad), '', bad)

        public = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 443))]
        with patch('paperdesk.morning_sources.socket.getaddrinfo', return_value=public):
            self.assertIsNone(morning_sources.resolve_public('example.com'))
        with patch('paperdesk.morning_sources.socket.getaddrinfo',
                   return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 443))]):
            with self.assertRaises(ValueError):
                morning_sources.resolve_public('example.com')
        with patch('paperdesk.morning_sources.socket.getaddrinfo', return_value=[]):
            with self.assertRaises(ValueError):
                morning_sources.resolve_public('example.com')

    def test_source_network_config_defaults_and_validation(self):
        cfg = morning.normalize_config({})
        self.assertEqual(cfg['network'], 'system')
        self.assertEqual(cfg['proxy_url'], '')
        self.assertEqual(morning.normalize_config({'network': 'direct'})['network'], 'direct')
        self.assertEqual(morning.normalize_config({'proxy_url': 'http://127.0.0.1:7897'})['proxy_url'],
                         'http://127.0.0.1:7897')
        with self.assertRaises(ValueError):
            morning.validate_config({'network': 'invalid'})
        for bad in (
            'ftp://127.0.0.1:7897',
            'http:///missing-host',
            'http://user:pass@127.0.0.1:7897',
            'http://127.0.0.1:7897#fragment',
        ):
            with self.assertRaises(ValueError):
                morning.validate_config({'proxy_url': bad})

    def test_safe_fetch_proxy_modes_are_selected_without_network(self):
        class Response:
            status = 200

            def __init__(self):
                self.read_count = 0

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _limit):
                if self.read_count:
                    return b''
                self.read_count += 1
                return b'ok'

        for network, proxy_url, expected in (
            ('direct', '', {}),
            ('system', '', {'https': 'http://system-proxy.test:8080'}),
            ('direct', 'http://127.0.0.1:7897',
             {'http': 'http://127.0.0.1:7897', 'https': 'http://127.0.0.1:7897'}),
        ):
            with self.subTest(network=network, proxy_url=proxy_url), \
                 patch('paperdesk.morning_sources.resolve_public'), \
                 patch('paperdesk.morning_sources.urllib.request.getproxies',
                       return_value={'https': 'http://system-proxy.test:8080'}), \
                 patch('paperdesk.morning_sources.urllib.request.build_opener') as build:
                opener = Mock()
                opener.open.return_value = Response()
                build.return_value = opener
                self.assertEqual(
                    morning_sources.safe_fetch('https://example.com/feed', network=network,
                                              proxy_url=proxy_url, retry_delay=0),
                    b'ok')
                handler = build.call_args.args[0]
                self.assertEqual(handler.proxies, expected)

    def test_safe_fetch_retries_transient_error_once_but_not_forbidden(self):
        class Response:
            status = 200

            def __init__(self):
                self.read_count = 0

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _limit):
                if self.read_count:
                    return b''
                self.read_count += 1
                return b'ok'

        with patch('paperdesk.morning_sources.resolve_public'), \
             patch('paperdesk.morning_sources.urllib.request.build_opener') as build:
            opener = Mock()
            opener.open.side_effect = [urllib.error.URLError(TimeoutError('timed out')), Response()]
            build.return_value = opener
            self.assertEqual(morning_sources.safe_fetch('https://example.com/feed', retry_delay=0), b'ok')
            self.assertEqual(opener.open.call_count, 2)
            self.assertEqual(build.call_count, 2)

        with patch('paperdesk.morning_sources.resolve_public'), \
             patch('paperdesk.morning_sources.urllib.request.build_opener') as build:
            opener = Mock()
            opener.open.side_effect = urllib.error.HTTPError(
                'https://example.com/feed', 403, 'Forbidden', {}, None)
            build.return_value = opener
            with self.assertRaises(morning_sources.FetchError):
                morning_sources.safe_fetch('https://example.com/feed', retry_delay=0)
            self.assertEqual(opener.open.call_count, 1)
            self.assertEqual(build.call_count, 1)

    def test_safe_fetch_decodes_gzip_with_or_without_header_and_enforces_limit(self):
        class Response:
            status = 200

            def __init__(self, raw, headers=None):
                self.raw = raw
                self.headers = headers or {}
                self.offset = 0

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, size=-1):
                if size is None or size < 0:
                    size = len(self.raw) - self.offset
                end = min(self.offset + size, len(self.raw))
                result = self.raw[self.offset:end]
                self.offset = end
                return result

        payload = b'<rss><channel><item><title>gzip</title></item></channel></rss>'
        for headers in ({'Content-Encoding': 'gzip'}, {}):
            with self.subTest(headers=headers), \
                 patch('paperdesk.morning_sources.resolve_public'), \
                 patch('paperdesk.morning_sources.urllib.request.build_opener') as build:
                opener = Mock()
                opener.open.return_value = Response(gzip.compress(payload), headers)
                build.return_value = opener
                self.assertEqual(
                    morning_sources.safe_fetch('https://example.com/feed', limit=len(payload),
                                              retry_delay=0),
                    payload)

        with patch('paperdesk.morning_sources.resolve_public'), \
             patch('paperdesk.morning_sources.urllib.request.build_opener') as build:
            opener = Mock()
            opener.open.return_value = Response(gzip.compress(b'x' * 65), {})
            build.return_value = opener
            with self.assertRaisesRegex(morning_sources.FetchError, '超过大小限制'):
                morning_sources.safe_fetch('https://example.com/feed', limit=64, retry_delay=0)

    def test_safe_fetch_retries_incomplete_read_and_temporary_tls_but_not_certificate_error(self):
        class Response:
            status = 200
            headers = {}

            def __init__(self):
                self.read_count = 0

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _limit):
                if self.read_count:
                    return b''
                self.read_count += 1
                return b'ok'

        with patch('paperdesk.morning_sources.resolve_public'), \
             patch('paperdesk.morning_sources.urllib.request.build_opener') as build:
            opener = Mock()
            opener.open.side_effect = [http.client.IncompleteRead(b'partial', 10), Response()]
            build.return_value = opener
            self.assertEqual(morning_sources.safe_fetch('https://example.com/feed', retry_delay=0), b'ok')
            self.assertEqual(opener.open.call_count, 2)

        with patch('paperdesk.morning_sources.resolve_public'), \
             patch('paperdesk.morning_sources.urllib.request.build_opener') as build:
            opener = Mock()
            opener.open.side_effect = [urllib.error.URLError(ssl.SSLEOFError('unexpected EOF')), Response()]
            build.return_value = opener
            self.assertEqual(morning_sources.safe_fetch('https://example.com/feed', retry_delay=0), b'ok')
            self.assertEqual(opener.open.call_count, 2)

        cert_error = ssl.SSLCertVerificationError(1, 'certificate verify failed')
        with patch('paperdesk.morning_sources.resolve_public'), \
             patch('paperdesk.morning_sources.urllib.request.build_opener') as build:
            opener = Mock()
            opener.open.side_effect = urllib.error.URLError(cert_error)
            build.return_value = opener
            with self.assertRaises(morning_sources.FetchError):
                morning_sources.safe_fetch('https://example.com/feed', retry_delay=0)
            self.assertEqual(opener.open.call_count, 1)

    def test_collect_passes_network_to_builtin_and_keeps_custom_three_args(self):
        cfg = morning.normalize_config({
            'sources': {'arxiv': True, 'hf': False, 'github': False, 'hn': False,
                        'official': False, 'custom': False, 'wechat': False},
        })
        builtin = Mock(return_value=[self.item(1)])
        old = morning_sources.SOURCE_FETCHERS['arxiv']
        try:
            morning_sources.SOURCE_FETCHERS['arxiv'] = builtin
            items, errors, stats = morning_sources.collect(
                cfg, DAY, network='direct', proxy_url='http://127.0.0.1:7897')
        finally:
            morning_sources.SOURCE_FETCHERS['arxiv'] = old
        self.assertEqual(len(items), 1)
        self.assertEqual(errors, [])
        self.assertEqual(stats['arXiv'], 1)
        self.assertEqual(builtin.call_args.kwargs['network'], 'direct')
        self.assertEqual(builtin.call_args.kwargs['proxy_url'], 'http://127.0.0.1:7897')

        custom = Mock(return_value=[self.item(2)])
        items, errors, stats = morning_sources.collect(
            cfg, DAY, fetchers={'arxiv': custom})
        self.assertEqual(len(items), 1)
        self.assertEqual(errors, [])
        self.assertEqual(custom.call_args.args[0], cfg)
        self.assertEqual(custom.call_args.args[1], DAY)
        self.assertEqual(len(custom.call_args.args), 3)

    def test_window_dedupe_and_source_failure_isolation(self):
        start = DAY - timedelta(hours=24)
        first = self.item(1, title='可靠研究方法与实验分析', url='https://example.com/a?utm_source=newsletter')
        duplicate_url = self.item(2, title='不同标题的重复链接', url='https://example.com/a?utm_campaign=x')
        duplicate_title = self.item(3, title=first['title'], url='https://example.com/other')
        too_old = self.item(4, published_at=(DAY - timedelta(hours=25)).isoformat())
        boundary = self.item(5, title='边界条目', url='https://example.com/boundary',
                             published_at=start.isoformat())
        rows = morning_sources.in_window_and_dedupe(
            [first, duplicate_url, duplicate_title, too_old, boundary], start, DAY)
        self.assertEqual([row['url'] for row in rows], [first['url'], boundary['url']])

        cfg = morning.normalize_config({
            'sources': {'arxiv': True, 'hf': False, 'github': False, 'hn': False,
                        'official': False, 'custom': True, 'wechat': False},
            'custom_rss': ['https://example.com/feed.xml'],
        })

        def broken(*_args):
            raise RuntimeError('one source failed')

        def feed(*_args):
            return [first]

        items, errors, stats = morning_sources.collect(
            cfg, DAY, fetchers={'arxiv': broken, 'feed': feed})
        self.assertEqual(len(items), 1)
        self.assertEqual(errors[0]['source'], 'arXiv')
        self.assertIn('one source failed', errors[0]['error'])
        self.assertEqual(stats['example.com/feed.xml'], 1)

    def test_rss_and_atom_parse_relative_links_and_images(self):
        rss = '''<?xml version="1.0"?>
<rss version="2.0"><channel><title>测试 RSS</title><item>
<title>RSS 条目</title><link>/paper/1</link>
<pubDate>Fri, 18 Dec 2026 10:00:00 GMT</pubDate>
<description><![CDATA[<p>Summary text <img src="/img/a.png"></p>]]></description>
</item></channel></rss>'''.encode('utf-8')
        rows = morning_sources.parse_feed(
            rss, 'https://example.com/feed.xml', source_type='article', source_name='自定义')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['url'], 'https://example.com/paper/1')
        self.assertEqual(rows[0]['image'], 'https://example.com/img/a.png')
        self.assertEqual(rows[0]['source'], '自定义')
        self.assertIn('Summary text', rows[0]['summary'])

        atom = b'''<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:media="http://search.yahoo.com/mrss/">
<title>Atom Feed</title><entry>
<title>Atom item</title><link rel="self" href="https://example.com/self"/>
<link rel="alternate" href="/post/2"/><id>tag:example.com,2026:2</id>
<published>2026-12-18T09:00:00Z</published><summary>Atom summary</summary>
<media:thumbnail url="/img/b.png"/></entry></feed>'''
        rows = morning_sources.parse_feed(atom, 'https://example.com/feed.xml', source_type='wechat')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['url'], 'https://example.com/post/2')
        self.assertEqual(rows[0]['image'], 'https://example.com/img/b.png')
        self.assertEqual(rows[0]['source_type'], 'wechat')

        with self.assertRaises(ValueError):
            morning_sources.parse_feed(b'<not-xml', 'https://example.com/feed.xml')

    def test_model_selection_grounding_and_rule_fallback(self):
        items = [self.item(1, summary='实验结果为 42。'),
                 self.item(2, summary='实验结果为 7。')]
        valid = '[{"index": 1, "category": "论文", "summary": "实验结果为 42。", "why": "可关注实验结论。"}]'
        with patch('paperdesk.morning.model_config.complete', return_value=valid):
            rows, used, error = morning._model_select(self.d, items, 1, day='2026-12-18')
        self.assertTrue(used)
        self.assertEqual(error, '')
        self.assertEqual(rows[0]['summary'], '实验结果为 42。')
        self.assertEqual(rows[0]['item']['title'], items[0]['title'])

        invalid = ('[{"index": 999, "category": "论文", "summary": "x", "why": "y"},'
                   '{"index": 1, "category": "不存在", "summary": "x", "why": "y"},'
                   '{"index": 1, "category": "论文", "summary": "结果为 999。", "why": "可关注。"}]')
        with patch('paperdesk.morning.model_config.complete', return_value=invalid):
            rows, used, error = morning._model_select(self.d, items, 1, day='2026-12-18')
        self.assertTrue(used)
        self.assertIn('42', rows[0]['summary'])
        self.assertNotIn('999', rows[0]['summary'])

        with patch('paperdesk.morning.model_config.complete', side_effect=ValueError('model-offline')):
            rows, used, error = morning._model_select(self.d, items, 1, day='2026-12-18')
        self.assertFalse(used)
        self.assertEqual(len(rows), 1)
        self.assertIn('模型筛选失败', error)
        self.assertEqual(morning._extract_json_array('说明\n[{"index": 1}]\n结束'), [{'index': 1}])
        self.assertEqual(
            morning._extract_json_array('[{"index": 1},{"index": 2, "summary": "incomplete'),
            [{'index': 1}])
        with self.assertRaises(ValueError):
            morning._extract_json_array('not json')

    def test_model_selection_retries_reasoning_only_and_recovers_partial_json(self):
        items = [self.item(1, summary='实验结果为 42。'),
                 self.item(2, summary='实验结果为 7。')]
        first = {'text': '', 'finish_reason': 'length', 'reasoning_tokens': 8000,
                 'reasoning_only': True, 'truncated': True}
        valid = '[{"index": 1, "category": "论文", "summary": "实验结果为 42。", "why": "可关注实验结论。"}]'
        with patch('paperdesk.morning.model_config.complete', side_effect=[first, valid]) as call:
            rows, used, error = morning._model_select(self.d, items, 2, day='2026-12-18')
        self.assertTrue(used)
        self.assertEqual(error, '')
        self.assertEqual(call.call_count, 2)
        self.assertEqual(call.call_args_list[0].kwargs['max_tokens'], 8000)
        self.assertEqual(call.call_args_list[1].kwargs['max_tokens'], 16000)
        self.assertEqual(len(rows), 2)
        self.assertTrue(all('暂无摘要' not in row['summary'] for row in rows))

        partial = ('[{"index": 1, "category": "论文", "summary": "实验结果为 42。", '
                   '"why": "可关注实验结论。"},{"index": 2, "category": "论文", "summary": "实验结果为')
        with patch('paperdesk.morning.model_config.complete', return_value=partial):
            rows, used, error = morning._model_select(self.d, items, 2, day='2026-12-18')
        self.assertTrue(used)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]['summary'], '实验结果为 42。')
        self.assertTrue(all('暂无摘要' not in row['summary'] for row in rows))

    def test_numeric_grounding_drops_only_unverified_sentence(self):
        item = self.item(1, summary='新方法在基准上提升明显。')
        kept = morning._grounded_summary('该研究提出新方法。实验提升 999%。结果值得关注。', item, 280)
        self.assertIn('该研究提出新方法', kept)
        self.assertIn('结果值得关注', kept)
        self.assertNotIn('999', kept)

    def test_missing_source_summary_gets_grounded_fallback(self):
        item = morning_sources.candidate(
            title='New model release', url='https://example.com/news', source='Hacker News',
            source_type='news', published_at=DAY.isoformat(),
            metrics={'points': 120, 'comments': 45})
        summary = morning._short_summary(item, 240)
        self.assertNotIn('暂无摘要', summary)
        self.assertNotIn('原文中没有', summary)
        self.assertNotIn('源站未提供', summary)
        self.assertIn('Hacker News', summary)
        self.assertIn('120', summary)

    def test_extract_article_removes_chrome_and_keeps_nested_body(self):
        raw = (
            '<html><head><title>Release note</title>'
            '<meta name="description" content="A short description"></head>'
            '<body><header>Site header</header><nav>Navigation menu</nav>'
            '<article class="post-content"><h1>Release note</h1>'
            '<div class="article-body"><p>第一段正文说明新版本的核心变化，并给出完整背景。</p>'
            '<p>第二段正文补充实现细节、适用范围和用户需要注意的升级步骤。</p>'
            '<p>第三段正文总结实际效果，便于读者理解这项更新的价值和限制。</p></div>'
            '</article><aside>Related links</aside><footer>Copyright footer</footer>'
            '<script>window.tracking = "noise";</script></body></html>'
        ).encode('utf-8')
        result = morning_sources.extract_article(raw)
        self.assertEqual(result['title'], 'Release note')
        self.assertEqual(result['description'], 'A short description')
        self.assertIn('第一段正文', result['content'])
        self.assertIn('第三段正文', result['content'])
        self.assertNotIn('Site header', result['content'])
        self.assertNotIn('Navigation menu', result['content'])
        self.assertNotIn('Related links', result['content'])
        self.assertNotIn('Copyright footer', result['content'])
        self.assertNotIn('window.tracking', result['content'])

    def test_extract_article_supports_json_ld_and_gb18030(self):
        body = '这是一段用于验证结构化正文提取的中文新闻内容，包含事件背景、关键细节和影响分析。' * 4
        payload = json.dumps({
            '@type': 'NewsArticle', 'headline': '结构化新闻',
            'description': '结构化摘要', 'articleBody': body,
        }, ensure_ascii=False)
        raw = ('<html><head><meta charset="gb18030"><script type="application/ld+json">'
               + payload + '</script></head><body></body></html>').encode('gb18030')
        result = morning_sources.extract_article(raw)
        self.assertEqual(result['title'], '结构化新闻')
        self.assertEqual(result['description'], '结构化摘要')
        self.assertIn('关键细节', result['content'])

    def test_news_selection_fetches_body_and_uses_model_deep_read_summary(self):
        items = [self.item(
            1, title='OpenAI 发布新推理工具', source='AI News', source_type='news',
            summary='', url='https://example.com/news/release')]
        article_text = (
            'OpenAI 今天发布面向开发者的新推理工具。该工具支持批量任务，'
            '官方测试显示吞吐量达到每秒 314 次推理，并可在本地环境运行。'
            '团队同时公布了迁移指南，帮助现有应用在不改写业务流程的情况下接入。'
        )
        first = ('[{"index": 1, "category": "动态", '
                 '"summary": "原文中没有摘要。", "why": "可关注。"}]')
        second = ('[{"index": 1, '
                  '"summary": "OpenAI 发布面向开发者的新推理工具，支持批量任务和本地运行，'
                  '官方测试吞吐量为每秒 314 次推理，并提供现有应用迁移指南。", '
                  '"why": "可关注新工具对开发成本和推理部署方式的影响。"}]')
        with patch('paperdesk.morning.sources.fetch_article',
                   return_value={'title': 'OpenAI 发布新推理工具',
                                 'description': '', 'content': article_text}) as fetch, \
             patch('paperdesk.morning.model_config.complete',
                   side_effect=[first, second]) as complete:
            rows, used, error = morning._model_select(
                self.d, items, 1, day='2026-12-18', network='direct',
                proxy_url='http://127.0.0.1:7897')

        self.assertTrue(used)
        self.assertEqual(error, '')
        self.assertEqual(complete.call_count, 2)
        self.assertEqual(fetch.call_args.kwargs['network'], 'direct')
        self.assertEqual(fetch.call_args.kwargs['proxy_url'], 'http://127.0.0.1:7897')
        second_system = complete.call_args_list[1].args[1][0]['content']
        second_user = complete.call_args_list[1].args[1][1]['content']
        self.assertIn('314 次推理', second_user)
        self.assertIn('严禁在 summary 或 why 中写', second_system)
        self.assertIn('314 次推理', rows[0]['summary'])
        self.assertNotIn('原文中没有', rows[0]['summary'])

    def test_news_fetch_failure_still_gets_model_summary_without_placeholder(self):
        items = [self.item(
            1, title='OpenAI 发布新工具', source='AI News', source_type='news',
            summary='', url='https://example.com/news/unavailable')]
        first = ('[{"index": 1, "category": "动态", '
                 '"summary": "原文中没有摘要，无法生成。", "why": "可关注。"}]')
        second = ('[{"index": 1, '
                  '"summary": "OpenAI 发布面向开发者的新工具，重点改善模型调用和本地部署体验。", '
                  '"why": "可关注新工具对开发者工作流的影响。"}]')
        with patch('paperdesk.morning.sources.fetch_article',
                   side_effect=morning_sources.FetchError('来源连接失败或超时')) as fetch, \
             patch('paperdesk.morning.model_config.complete',
                   side_effect=[first, second]) as complete:
            rows, used, error = morning._model_select(self.d, items, 1, day='2026-12-18')

        self.assertTrue(used)
        self.assertEqual(error, '')
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(complete.call_count, 2)
        self.assertIn('OpenAI 发布面向开发者的新工具', rows[0]['summary'])
        self.assertNotIn('原文中没有', rows[0]['summary'])
        self.assertNotIn('无法生成', rows[0]['summary'])

    def test_model_config_reports_reasoning_only_response(self):
        payload = {
            'choices': [{'message': {'content': '', 'reasoning_content': 'thinking'},
                         'finish_reason': 'length'}],
            'usage': {'completion_tokens_details': {'reasoning_tokens': 1800}},
        }
        details = model_config._response_details('chat', payload)
        self.assertTrue(details['reasoning_only'])
        self.assertTrue(details['truncated'])
        with self.assertRaisesRegex(ValueError, '思考过程耗尽输出预算'):
            model_config._response_text('chat', payload)

    def test_html_contains_source_link_slot_and_no_disclaimer(self):
        key = 'a' * 64
        item = self.item(1, title='Paper <script>alert(1)</script> & more',
                         url='https://example.com/paper?x=1',
                         summary='研究 AI 生成模型，实验提升 5%。')
        selected = [{
            'item': item, 'category': '论文', 'summary': '研究 AI 生成模型，实验提升 5%。',
            'why': '值得关注。', 'image_key': key,
        }]
        text = morning._build_html('2026-12-18', selected, morning.normalize_config({}))
        self.assertIn('https://example.com/paper?x=1', text)
        self.assertNotIn('<a href=', text)
        self.assertIn('原文链接', text)
        self.assertIn('复制到浏览器打开', text)
        self.assertIn('src="paperdesk:' + key + '"', text)
        self.assertNotIn('<img src="http', text)
        self.assertIn('Paper &amp; more', text)
        self.assertNotIn('<script>', text)
        self.assertNotIn('alert(1)', text)
        self.assertNotIn('由 AI 生成', text)
        self.assertNotIn('仅供参考', text)

    def test_draft_sets_wechat_content_source_url(self):
        wx = wechat.WeChat('wx', 'secret')
        with patch.object(wx, 'call', return_value={'media_id': 'draft'}) as call:
            wx.draft({
                'title': '早报',
                'html': '<p><a href="https://example.com/a?x=1&amp;y=2">阅读原文</a></p>',
                'source_url': 'https://example.com/a?x=1&y=2',
            }, 'cover')
        article = call.call_args[0][1]['articles'][0]
        self.assertEqual(article['content_source_url'], 'https://example.com/a?x=1&y=2')
        self.assertEqual(article['thumb_media_id'], 'cover')

        # Older snapshots may not carry source_url; recover the first safe anchor.
        with patch.object(wx, 'call', return_value={'media_id': 'draft'}) as call:
            wx.draft({
                'title': '早报',
                'html': '<p><a href="https://example.com/b?x=1&amp;y=2">阅读原文</a></p>',
            }, 'cover')
        article = call.call_args[0][1]['articles'][0]
        self.assertEqual(article['content_source_url'], 'https://example.com/b?x=1&y=2')

        with patch.object(wx, 'call', return_value={'media_id': 'draft'}) as call:
            wx.draft({
                'title': '早报',
                'html': '<p><a href="javascript:alert(1)">阅读原文</a></p>',
            }, 'cover')
        article = call.call_args[0][1]['articles'][0]
        self.assertNotIn('content_source_url', article)

    def test_archive_versions_preview_and_empty_report(self):
        items = [self.item(1), self.item(2)]
        row = self.generate(items)
        folder = self.d.base / 'morning'
        html_path = folder / '2026-12-18.html'
        cover_path = folder / '2026-12-18.png'
        self.assertTrue(html_path.is_file())
        self.assertTrue(cover_path.is_file())
        self.assertEqual(row['state'], 'local')
        self.assertEqual(row['count'], 2)
        self.assertIn(row['id'], self.d.state['morning']['reports'])
        self.assertEqual(row['source_url'], 'https://example.com/paper-1')
        saved = html_path.read_text(encoding='utf-8')
        self.assertIn('论文 1', saved)
        self.assertNotIn('<a href=', saved)
        self.assertIn('原文链接', saved)
        self.assertIn('https://example.com/paper-1', saved)
        preview = morning.preview(self.d, {'id': row['id']})
        self.assertIn('AI 综合早报', preview['html'])
        self.assertTrue(preview['cover'])
        self.assertFalse(preview['canPush'])

        second = self.generate(items)
        self.assertEqual(second['id'], '2026-12-18-v2')
        self.assertTrue((folder / '2026-12-18-v2.html').is_file())
        self.assertTrue(html_path.is_file())
        self.assertEqual(html_path.read_text(encoding='utf-8'), saved)

        empty = self.generate([], now=DAY + timedelta(days=1))
        self.assertTrue(empty['empty'])
        self.assertEqual(empty['state'], 'local')
        self.assertTrue((folder / '2026-12-19.html').is_file())
        with self.assertRaises(ValueError):
            morning.push(self.d, {'id': empty['id']})

    def test_missing_wechat_keeps_local_archive_and_blocks_delivery(self):
        cfg = morning.normalize_config({'delivery': 'draft'})
        row = self.generate([self.item(1)], config=cfg)
        self.assertEqual(row['state'], 'blocked')
        self.assertEqual(row['blocked_reason'], 'wechat_missing')
        self.assertIn('尚未配置', row['error'])
        self.assertTrue((self.d.base / 'morning' / row['filename']).is_file())

    def test_wechat_draft_upload_replaces_images_and_never_publishes(self):
        self.configure_wechat()
        key = hashlib.sha256(PNG).hexdigest()
        (self.d.base / 'figures').mkdir(parents=True, exist_ok=True)
        desk.store(self.d.base / 'figures' / (key + '.png'), PNG)
        item = self.item(1, image='https://example.com/figure.png')
        with patch('paperdesk.morning._cache_image', return_value=key):
            row = self.generate([item], config=morning.normalize_config({'delivery': 'draft'}))
        self.assertEqual(row['state'], 'ready')
        self.assertIn('paperdesk:' + key, row['html'])
        archived = (self.d.base / 'morning' / row['filename']).read_text(encoding='utf-8')
        self.assertIn('data:image/png;base64,', archived)

        fake = self.fake_client()
        self.d.wechat_client = Mock(return_value=fake)
        result = morning.push(self.d, {'id': row['id']})
        self.assertEqual(result['state'], 'drafted')
        self.assertEqual(result['draft_id'], 'draft-receipt')
        fake.submit.assert_not_called()
        fake.upload_image.assert_called_once()
        fake.cover.assert_called_once()
        fake.draft.assert_called_once()
        payload = fake.draft.call_args[0][0]
        self.assertEqual(payload['source_url'], 'https://example.com/paper-1')
        self.assertIn('https://mmbiz.qpic.cn/mmbiz_png/test/0', payload['html'])
        self.assertNotIn('paperdesk:', payload['html'])
        again = morning.push(self.d, {'id': row['id']})
        self.assertEqual(again['draft_id'], 'draft-receipt')
        self.assertEqual(fake.draft.call_count, 1)
        self.assertNotIn('https://mmbiz.qpic.cn', archived)

        # Only an explicit resubmit can replace the current receipt and refresh assets.
        data = {'id': row['id']}
        for view in (morning.public(self.d)['reports'][0], morning.preview(self.d, data)):
            self.assertTrue(view['canResubmit'])
            self.assertFalse(view['canPush'])
            self.assertFalse(view['canRetry'])
        updated_cover = PNG + b'new-cover'
        desk.store(self.d.base / 'morning' / row['cover_file'], updated_cover)
        row['publish_id'] = 'stale-publish-id'
        fake.upload_image.return_value = 'https://mmbiz.qpic.cn/mmbiz_png/new/0'
        fake.cover.return_value = 'new-cover-media'
        fake.draft.return_value = 'second-receipt'
        second = action(self.d, '/api/morning/resubmit', data)
        self.assertEqual(second['state'], 'drafted')
        self.assertEqual(second['draft_id'], 'second-receipt')
        self.assertTrue(second['report']['canResubmit'])
        saved = json.loads(self.d.path.read_text(encoding='utf-8'))['morning']['reports'][row['id']]
        self.assertEqual(saved['previous_draft_id'], result['draft_id'])
        self.assertEqual(saved['draft_id'], 'second-receipt')
        self.assertFalse(saved.get('publish_id'))
        self.assertEqual(saved['image_urls'], {key: fake.upload_image.return_value})
        self.assertEqual(saved['media'], 'new-cover-media')
        self.assertEqual(fake.upload_image.call_count, 2)
        self.assertEqual(fake.cover.call_count, 2)
        fake.cover.assert_called_with(updated_cover)
        payload, media = fake.draft.call_args.args
        self.assertEqual(media, 'new-cover-media')
        self.assertIn(fake.upload_image.return_value, payload['html'])
        self.assertEqual(morning.push(self.d, data)['draft_id'], 'second-receipt')
        with self.assertRaises(ValueError):
            morning.retry(self.d, data)
        self.assertEqual(fake.draft.call_count, 2)
        fake.submit.assert_not_called()
        fake.status.assert_not_called()

    def test_resubmit_permissions_and_rejections_do_not_change_receipts(self):
        self.configure_wechat()
        row = self.generate([self.item()])
        data = {'id': row['id']}
        self.d.wechat_client = Mock(return_value=self.fake_client())

        def denied():
            before = dict(row)
            self.assertFalse(morning.public(self.d)['reports'][0]['canResubmit'])
            self.assertFalse(morning.preview(self.d, data)['canResubmit'])
            with self.assertRaises(ValueError):
                morning.resubmit(self.d, data)
            self.assertEqual(row, before)

        denied()  # No original draft.
        row.update(state='drafted', draft_id='existing', media='cover')
        with self.assertRaises(ValueError):
            morning.resubmit(self.d, {})
        for changes in ({'state': 'uncertain'}, {'state': 'writing'}, {'empty': True}):
            with self.subTest(**changes), patch.dict(row, changes):
                denied()
        with patch.dict(self.d.settings, {'secret': ''}):
            denied()
        for flag in ('morning_delivery_busy', 'wx_busy'):
            with self.subTest(flag=flag), patch.object(self.d, flag, True):
                denied()
        self.d.wechat_client.assert_not_called()

    def test_resubmit_failure_cannot_reuse_old_receipt(self):
        self.configure_wechat()
        for n, failure in enumerate(('client', 'refused', 'uncertain'), 1):
            with self.subTest(failure=failure):
                row = self.generate([self.item(n)])
                data = {'id': row['id']}
                fake = self.fake_client()
                self.d.wechat_client = Mock(return_value=fake)
                morning.push(self.d, data)
                if failure == 'client':
                    self.d.wechat_client.side_effect = ValueError('offline')
                elif failure == 'refused':
                    fake.draft.side_effect = wechat.Refused('没有接口权限', 48001)
                else:
                    fake.draft.side_effect = wechat.Unknown()
                result = morning.resubmit(self.d, data)
                expected = 'uncertain' if failure == 'uncertain' else 'blocked'
                self.assertEqual(result['state'], expected)
                self.assertEqual(result['draft_id'], '')
                self.assertEqual(row['previous_draft_id'], 'draft-receipt')
                self.assertFalse(self.d.morning_delivery_busy)
                for view in (result['report'], morning.public(self.d)['reports'][0], morning.preview(self.d, data)):
                    self.assertFalse(view['canResubmit'])
                    self.assertFalse(view['draft_id'])
                    self.assertEqual(view['state'], expected)
                with self.assertRaises(ValueError):
                    morning.resubmit(self.d, data)
                if failure == 'client':
                    self.assertFalse(row.get('operation'))
                    self.assertFalse(row['media'])
                elif failure == 'uncertain':
                    for fn in (morning.push, morning.retry):
                        with self.assertRaises(ValueError):
                            fn(self.d, data)
                    self.assertEqual(fake.draft.call_count, 2)
                else:
                    fake.draft.side_effect = None
                    fake.draft.return_value = 'retried'
                    self.assertEqual(morning.retry(self.d, data)['draft_id'], 'retried')
                    self.assertEqual(row['previous_draft_id'], 'draft-receipt')
                fake.submit.assert_not_called()

    def test_delivery_refused_retries_and_unknown_stays_uncertain(self):
        self.configure_wechat()
        cfg = morning.normalize_config({'delivery': 'draft'})
        row = self.generate([self.item(1)], config=cfg)
        fake = self.fake_client()
        fake.draft.side_effect = wechat.Refused('公众号没有该接口权限', 48001)
        self.d.wechat_client = Mock(return_value=fake)
        result = morning.push(self.d, {'id': row['id']})
        self.assertEqual(result['state'], 'blocked')
        self.assertEqual(result['draft_id'], '')
        self.assertIn('没有该接口权限', result['error'])

        fake.draft.side_effect = None
        fake.draft.return_value = 'draft-after-retry'
        retried = morning.retry(self.d, {'id': row['id']})
        self.assertEqual(retried['state'], 'drafted')
        self.assertEqual(retried['draft_id'], 'draft-after-retry')

        row2 = self.generate([self.item(2)], config=cfg, now=DAY + timedelta(days=1))
        fake2 = self.fake_client()
        fake2.draft.side_effect = wechat.Unknown()
        self.d.wechat_client = Mock(return_value=fake2)
        unknown = morning.push(self.d, {'id': row2['id']})
        self.assertEqual(unknown['state'], 'uncertain')
        with self.assertRaises(ValueError):
            morning.push(self.d, {'id': row2['id']})
        with self.assertRaises(ValueError):
            morning.retry(self.d, {'id': row2['id']})
        self.assertEqual(fake2.draft.call_count, 1)

    def test_recover_interrupted_runs_and_delivery(self):
        state = self.d.state['morning']
        state['reports'] = {
            'draft': {'id': 'draft', 'state': 'writing', 'operation': 'draft'},
            'image': {'id': 'image', 'state': 'writing', 'operation': 'image'},
        }
        state['runs'] = {
            'run': {'id': 'run', 'state': 'running', 'logs': []},
            'queued': {'id': 'queued', 'state': 'queued', 'logs': []},
        }
        self.d.morning_run_busy = True
        self.d.morning_delivery_busy = True
        morning.recover(self.d)
        self.assertEqual(state['reports']['draft']['state'], 'uncertain')
        self.assertEqual(state['reports']['image']['state'], 'blocked')
        self.assertTrue(all(run['state'] == 'interrupted' for run in state['runs'].values()))
        self.assertFalse(self.d.morning_run_busy)
        self.assertFalse(self.d.morning_delivery_busy)

    def test_tick_schedules_once_and_auto_delivery_skips_uncertain(self):
        self.d.settings['morning'] = morning.normalize_config({
            'enabled': True, 'schedule': '07:00', 'delivery': 'local',
        })
        self.d.state['morning']['scheduled'] = ''
        thread = Mock()
        with patch('paperdesk.morning.threading.Thread', return_value=thread) as factory:
            morning.tick(self.d, '2026-12-18', '07:00')
            morning.tick(self.d, '2026-12-18', '07:05')
        self.assertEqual(self.d.state['morning']['scheduled'], '2026-12-18')
        self.assertEqual(factory.call_count, 1)
        thread.start.assert_called_once()
        self.d.morning_run_busy = False

        self.configure_wechat()
        self.d.settings['morning'] = morning.normalize_config({'enabled': False, 'delivery': 'draft'})
        self.d.state['morning']['reports'] = {
            'u': {'id': 'u', 'day': '2026-12-18', 'state': 'uncertain', 'empty': False, 'draft_id': ''},
        }
        with patch('paperdesk.morning.threading.Thread') as delivery_thread:
            morning.tick(self.d, '2026-12-18', '08:00')
        delivery_thread.assert_not_called()

        self.d.state['morning']['reports'] = {
            'r': {'id': 'r', 'day': '2026-12-18', 'state': 'ready', 'empty': False, 'draft_id': ''},
        }
        with patch('paperdesk.morning.threading.Thread') as delivery_thread:
            morning.tick(self.d, '2026-12-18', '08:00')
        delivery_thread.assert_called_once()
        self.assertTrue(self.d.morning_delivery_busy)
        self.d.morning_delivery_busy = False

    def test_public_view_and_errors_do_not_leak_credentials_or_paths(self):
        self.d.settings.update(appid='wx-secret-app', secret='wechat-secret-file',
                               model_api_key='sk-model-secret', api_key='sk-model-secret')
        desk.store(self.d.base / 'wechat-secret-file', b'app-secret-value')
        self.d.state['morning']['runs'] = {
            'run1': {'id': 'run1', 'state': 'failed', 'message': 'model-offline',
                     'logs': [{'time': '07:00:00', 'stage': 'error', 'message': '模型筛选不可用'}],
                     'errors': [{'source': 'arXiv', 'error': '来源读取失败'}]},
        }
        self.d.state['morning']['reports'] = {
            'r': {'id': 'r', 'day': '2026-12-18', 'state': 'blocked',
                  'error': '微信公众号凭据不可用，请重新配置。', 'empty': False, 'draft_id': ''},
        }
        payload = json.dumps(morning.public(self.d), ensure_ascii=False)
        for secret in ('wx-secret-app', 'wechat-secret-file', 'app-secret-value', 'sk-model-secret'):
            self.assertNotIn(secret, payload)
        for leaked in (str(self.d.base), '/home/', '/mnt/', 'C:\\\\'):
            self.assertNotIn(leaked, payload)
        self.assertEqual(morning._safe_error(RuntimeError('wechat-access_token=abc'), 'fallback'), 'fallback')
        self.assertEqual(morning._safe_error(RuntimeError('Bearer abc'), 'fallback'), 'fallback')
        self.assertEqual(morning._safe_error(RuntimeError('C:\\Users\\me\\secret'), 'fallback'), 'fallback')
        self.assertEqual(morning._safe_error(RuntimeError('/home/me/secret'), 'fallback'), 'fallback')
        self.assertEqual(morning._safe_error(RuntimeError('普通错误'), 'fallback'), '普通错误')


if __name__ == '__main__':
    unittest.main()
