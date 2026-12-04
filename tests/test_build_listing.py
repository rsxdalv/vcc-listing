import hashlib
import io
import json
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import build_listing as bl  # noqa: E402

PKG = "com.example.pkg"
MANIFEST = {"name": PKG, "displayName": "Example", "version": "1.2.3", "unity": "2022.3",
            "dependencies": {"com.unity.test-framework": "1.1.33"}}


def make_tar(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in files.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def manifest_bytes(**over) -> bytes:
    return json.dumps({**MANIFEST, **over}).encode()


class ExtractTests(unittest.TestCase):
    def test_upm_tgz_layout(self):
        data = make_tar({"package/package.json": manifest_bytes(), "package/Editor/a.cs": b"x",
                         "package/Editor/a.cs.meta": b"m"})
        with tempfile.TemporaryDirectory() as d:
            bl.extract_package(data, Path(d) / "p", None)
            self.assertTrue((Path(d) / "p/package.json").is_file())
            self.assertTrue((Path(d) / "p/Editor/a.cs.meta").is_file())

    def test_source_tarball_layout(self):
        data = make_tar({"o-r-abc/README.md": b"root", "o-r-abc/Sub/Pkg/package.json": manifest_bytes(),
                         "o-r-abc/Sub/Pkg/Runtime/b.cs": b"y", "o-r-abc/Other/c.cs": b"z"})
        with tempfile.TemporaryDirectory() as d:
            bl.extract_package(data, Path(d) / "p", "Sub/Pkg")
            self.assertTrue((Path(d) / "p/Runtime/b.cs").is_file())
            self.assertFalse((Path(d) / "p/README.md").exists())
            self.assertFalse((Path(d) / "p/Other").exists())

    def test_missing_subpath_fails(self):
        data = make_tar({"o-r-abc/README.md": b"root"})
        with tempfile.TemporaryDirectory() as d, self.assertRaises(FileNotFoundError):
            bl.extract_package(data, Path(d) / "p", "Sub/Pkg")

    def test_path_traversal_rejected(self):
        data = make_tar({"package/../evil.txt": b"x"})
        with tempfile.TemporaryDirectory() as d, self.assertRaises(ValueError):
            bl.extract_package(data, Path(d) / "p", None)


class PackageTests(unittest.TestCase):
    def build(self, d: Path):
        pkg = d / "pkg"
        (pkg / "Editor").mkdir(parents=True)
        (pkg / "package.json").write_bytes(manifest_bytes())
        (pkg / "Editor/a.cs").write_text("x")
        (pkg / "Editor/a.cs.meta").write_text("m")
        return bl.build_version(pkg, d / "out", PKG, "1.2.3")

    def test_zip_has_manifest_at_root_and_sha_matches(self):
        with tempfile.TemporaryDirectory() as d:
            z, j, v = self.build(Path(d))
            self.assertEqual(v, "1.2.3")
            names = zipfile.ZipFile(z).namelist()
            self.assertIn("package.json", names)
            self.assertIn("Editor/a.cs.meta", names)
            entry = json.loads(j.read_text())
            self.assertEqual(entry["zipSHA256"], hashlib.sha256(z.read_bytes()).hexdigest())
            self.assertEqual(entry["dependencies"], MANIFEST["dependencies"])  # untouched

    def test_zip_is_reproducible(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            ja = json.loads(self.build(Path(a))[1].read_text())
            jb = json.loads(self.build(Path(b))[1].read_text())
            self.assertEqual(ja["zipSHA256"], jb["zipSHA256"])

    def test_wrong_package_name_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            pkg = Path(d) / "pkg"
            pkg.mkdir()
            (pkg / "package.json").write_bytes(manifest_bytes(name="com.other"))
            with self.assertRaises(ValueError):
                bl.build_version(pkg, Path(d) / "out", PKG, None)


class ListingTests(unittest.TestCase):
    cfg = {"listing": {"name": "L", "id": "com.x.l", "url": "https://x.github.io/r/index.json",
                       "author": {"name": "me", "url": "https://github.com/me"}},
           "sources": [{"package": PKG}]}

    def test_listing_shape_and_ordering(self):
        pk = {PKG: {"1.2.3": {**MANIFEST, "url": "u3"}, "1.10.0": {**MANIFEST, "version": "1.10.0", "url": "u10"},
                    "1.9.0": {**MANIFEST, "version": "1.9.0", "url": "u9"}}}
        out = bl.render_listing(self.cfg, pk)
        self.assertEqual(list(out["packages"][PKG]["versions"]), ["1.10.0", "1.9.0", "1.2.3"])
        self.assertEqual(out["url"], self.cfg["listing"]["url"])
        self.assertEqual(out["author"], "me")

    def test_renderer_subset(self):
        src = ("A{{~ if x.y; ~}} [{{ x.y }}] {{~ end; ~}}B"
               "{{ if x.z; x.z; else; \"dflt\"; end; }}"
               "{{~ for i in items ~}}<{{ i.n }}>{{~ end ~}}")
        ctx = {"x": {"y": "<&>"}, "items": [{"n": 1}, {"n": 2}]}
        self.assertEqual(bl.render_template(src, ctx, lambda s: s.upper()), "A[<&>]BDFLT<1><2>")
        self.assertEqual(bl.render_template(src, {"x": {}, "items": []}, str), "ABdflt")

    def test_site_from_real_website_templates(self):
        listing = bl.render_listing(self.cfg, {PKG: {"1.2.3": {**MANIFEST, "description": 'He said "hi" </script>',
                                                              "url": "https://z/p.zip"}}})
        with tempfile.TemporaryDirectory() as d:
            bl.build_site(self.cfg, listing, Path(d), bl.ROOT / "Website")
            page = (Path(d) / "index.html").read_text()
            js = (Path(d) / "app.js").read_text()
            self.assertNotIn("{{", page + js)
            self.assertIn('value="https://x.github.io/r/index.json"', page)
            self.assertNotIn("template-package-listing/index.json", page)
            self.assertIn('data-package-id="com.example.pkg"', page)
            self.assertIn('data-package-url="https://z/p.zip"', page)
            self.assertIn('const LISTING_URL = "https://x.github.io/r/index.json";', js)
            self.assertIn('He said \\"hi\\" <\\/script>', js)  # JS-escaped, cannot break out
            self.assertTrue((Path(d) / "styles.css").is_file())



class PassthroughTests(unittest.TestCase):
    def setUp(self):
        self._orig = (bl.http_get, bl.api_get_all)

    def tearDown(self):
        bl.http_get, bl.api_get_all = self._orig

    def test_github_repo_releases(self):
        manifest = json.dumps({**MANIFEST, "name": "com.other.tool", "version": "0.1.0"}).encode()
        rels = [
            {"draft": False, "assets": [
                {"name": "package.json", "browser_download_url": "https://x/package.json"},
                {"name": "com.other.tool-0.1.0.unitypackage", "browser_download_url": "https://x/u"},
                {"name": "com.other.tool-0.1.0.zip", "browser_download_url": "https://x/tool.zip"}]},
            {"draft": False, "assets": [{"name": "notes.txt", "browser_download_url": "https://x/n"}]},
            {"draft": True, "assets": [{"name": "package.json", "browser_download_url": "https://x/d"}]},
        ]
        bl.api_get_all = lambda path, **k: rels
        bl.http_get = lambda url, accept="": manifest
        out = bl.collect_github_repo("o/r")
        self.assertEqual(list(out), ["com.other.tool"])
        self.assertEqual(out["com.other.tool"]["0.1.0"]["url"], "https://x/tool.zip")

    def test_zip_urls(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("package.json", json.dumps({**MANIFEST, "name": "com.vrchat.udonsharp", "version": "1.1.7"}))
        data = buf.getvalue()
        bl.http_get = lambda url, accept="": data
        out = bl.collect_zip_urls("com.vrchat.udonsharp", ["https://x/a.zip"])
        e = out["com.vrchat.udonsharp"]["1.1.7"]
        self.assertEqual(e["url"], "https://x/a.zip")
        self.assertEqual(e["zipSHA256"], hashlib.sha256(data).hexdigest())
        with self.assertRaises(ValueError):
            bl.collect_zip_urls("com.wrong.name", ["https://x/a.zip"])


if __name__ == "__main__":
    unittest.main()
