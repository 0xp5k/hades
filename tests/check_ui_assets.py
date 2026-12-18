"""Check the static page and its browser icons without loading any tasks."""
import struct
import sys
import threading
import unittest
from html.parser import HTMLParser
from pathlib import Path
from urllib.request import urlopen
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import api


class Icons(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "link" and attrs.get("rel") == "icon":
            self.links.append(attrs["href"])


class PageAssets(unittest.TestCase):
    def test_browser_icons(self):
        with api.make_server(0) as server:
            origin = "http://127.0.0.1:%d" % server.server_port
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with urlopen(origin + "/", timeout=5) as page:
                    icons = Icons()
                    icons.feed(page.read().decode())
                self.assertIn("/favicon.ico", icons.links)
                self.assertIn("/favicon.svg", icons.links)
                with urlopen(origin + "/favicon.svg", timeout=5) as svg:
                    self.assertEqual(svg.headers.get_content_type(), "image/svg+xml")
                    self.assertEqual(ElementTree.fromstring(svg.read()).tag, "{http://www.w3.org/2000/svg}svg")
                with urlopen(origin + "/favicon.ico", timeout=5) as ico:
                    self.assertEqual(ico.headers.get_content_type(), "image/x-icon")
                    data = ico.read()
                reserved, kind, count = struct.unpack_from("<HHH", data)
                self.assertEqual((reserved, kind), (0, 1))
                sizes = set()
                for i in range(count):
                    width, height, size, offset = struct.unpack_from("<BB6xII", data, 6 + 16 * i)
                    self.assertEqual(width, height)
                    self.assertLessEqual(offset + size, len(data))
                    self.assertEqual(data[offset:offset + 8], b"\x89PNG\r\n\x1a\n")
                    sizes.add(width)
                self.assertTrue({16, 32} <= sizes)
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    unittest.main()
