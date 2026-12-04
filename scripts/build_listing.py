#!/usr/bin/env python3
"""Mirror upstream Unity packages as VPM (VRChat Creator Companion) packages.

For every entry in sources.json:
  1. list the upstream GitHub releases whose tag matches `tagPattern`,
  2. for each of the newest `keepVersions` that is not mirrored yet, download the
     upstream package (signed .tgz asset if present, otherwise the tag's source
     tarball), repackage it as a zip with package.json at the zip root, and publish
     it as a release of *this* repository together with a `package.json` asset,
  3. rebuild index.json + index.html from this repository's releases, plus any packages
     listed as-is via `githubRepos` / `packages` (same shape as the official template).

Only the standard library is used. Network access is only needed by `sync`;
`listing` reads this repository's releases, `package` works on local files.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

API = "https://api.github.com"
ROOT = Path(__file__).resolve().parent.parent
FIXED_ZIP_TIME = (1980, 1, 1, 0, 0, 0)  # reproducible zips -> stable zipSHA256


# --------------------------------------------------------------------------- helpers
def log(msg: str) -> None:
    print(msg, flush=True)


def http_get(url: str, accept: str = "application/vnd.github+json") -> bytes:
    headers = {"Accept": accept, "User-Agent": "vpm-listing-builder"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token and urllib.parse.urlparse(url).hostname in ("api.github.com",):
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read()


def api_get_all(path: str, max_pages: int = 5) -> list[dict]:
    out: list[dict] = []
    for page in range(1, max_pages + 1):
        sep = "&" if "?" in path else "?"
        chunk = json.loads(http_get(f"{API}{path}{sep}per_page=100&page={page}"))
        out.extend(chunk)
        if len(chunk) < 100:
            break
    return out


def version_key(v: str) -> tuple:
    return tuple(int(p) if p.isdigit() else p for p in re.split(r"[.\-+]", v))


def own_tag(package: str, version: str) -> str:
    return f"{package}-{version}"


# --------------------------------------------------------------------------- packaging
def extract_package(tar_bytes: bytes, dest: Path, subpath: str | None) -> None:
    """Extract a package folder from a tarball into `dest`.

    `subpath` None  -> UPM tgz layout: everything lives under `package/`.
    `subpath` given -> GitHub source tarball: `<owner-repo-sha>/<subpath>/...`.
    """
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:*") as tf:
        names = [m.name for m in tf.getmembers()]
        if subpath is None:
            prefix = "package/"
        else:
            top = names[0].split("/", 1)[0]
            prefix = f"{top}/{subpath.strip('/')}/"
        found = False
        for m in tf.getmembers():
            if not m.name.startswith(prefix) or not (m.isfile() or m.isdir()):
                continue
            rel = m.name[len(prefix):]
            if not rel:
                continue
            target = (dest / rel).resolve()
            if dest.resolve() not in target.parents:
                raise ValueError(f"unsafe path in tarball: {m.name}")
            found = True
            if m.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(tf.extractfile(m).read())
        if not found:
            raise FileNotFoundError(f"no files under '{prefix}' in tarball")


def make_zip(pkg_dir: Path, zip_path: Path) -> str:
    """Zip `pkg_dir` with package.json at the zip root; return the sha256."""
    if not (pkg_dir / "package.json").is_file():
        raise FileNotFoundError(f"{pkg_dir}/package.json missing")
    files = sorted(p for p in pkg_dir.rglob("*") if p.is_file())
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for f in files:
            info = zipfile.ZipInfo(f.relative_to(pkg_dir).as_posix(), FIXED_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, f.read_bytes())
    return hashlib.sha256(zip_path.read_bytes()).hexdigest()


def build_version(pkg_dir: Path, out_dir: Path, package: str, expect_version: str | None):
    """Return (zip_path, package_json_path) for a package folder."""
    manifest = json.loads((pkg_dir / "package.json").read_text("utf-8"))
    if manifest.get("name") != package:
        raise ValueError(f"package.json name {manifest.get('name')!r} != {package!r}")
    version = manifest["version"]
    if expect_version and version != expect_version:
        # The upstream tag and the version inside package.json disagree. Trust
        # package.json (that is what Unity/VCC will see) but make noise about it.
        log(f"  warning: tag says {expect_version}, package.json says {version}")
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / f"{package}-{version}.zip"
    sha = make_zip(pkg_dir, zip_path)
    # This file is the listing entry for the version (minus `url`, added later).
    entry = dict(manifest)
    entry["zipSHA256"] = sha
    json_path = out_dir / f"{package}-{version}.package.json"
    json_path.write_text(json.dumps(entry, indent=2, ensure_ascii=False) + "\n", "utf-8")
    return zip_path, json_path, version


# --------------------------------------------------------------------------- sync
def gh(*args: str) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def sync(cfg: dict, repo: str, dry_run: bool) -> None:
    pattern_cache = {}
    own_releases = api_get_all(f"/repos/{repo}/releases")
    own_tags = {r["tag_name"] for r in own_releases}
    for src in cfg["sources"]:
        pat = pattern_cache.setdefault(src["tagPattern"], re.compile(src["tagPattern"]))
        upstream = src["upstream"]
        rels = [r for r in api_get_all(f"/repos/{upstream}/releases")
                if not r["draft"] and not r["prerelease"] and pat.match(r["tag_name"])]
        rels.sort(key=lambda r: version_key(r["tag_name"]), reverse=True)
        wanted = rels[: int(cfg.get("keepVersions", 5))]
        log(f"{upstream}: {len(rels)} matching releases, mirroring newest {len(wanted)}")
        for rel in wanted:
            tag = rel["tag_name"]
            if own_tag(src["package"], tag) in own_tags:
                log(f"  {tag}: already mirrored")
                continue
            log(f"  {tag}: building")
            tgz = next((a for a in rel["assets"]
                        if a["name"].startswith(src["package"] + "-") and a["name"].endswith(".tgz")), None)
            with tempfile.TemporaryDirectory() as tmp:
                tmp = Path(tmp)
                if tgz:
                    log(f"    using release asset {tgz['name']}")
                    data = http_get(tgz["browser_download_url"], "application/octet-stream")
                    extract_package(data, tmp / "pkg", None)
                else:
                    log("    no .tgz asset, using source tarball")
                    data = http_get(rel["tarball_url"], "application/vnd.github+json")
                    extract_package(data, tmp / "pkg", src["path"])
                zip_path, json_path, version = build_version(tmp / "pkg", tmp / "out", src["package"], tag)
                tag_out = own_tag(src["package"], version)
                if tag_out in own_tags:
                    log(f"    {tag_out} already mirrored (package.json version differs from tag)")
                    continue
                notes = (
                    f"Unofficial VPM repackage of [{upstream} {tag}]({rel['html_url']}).\n\n"
                    f"Files are unchanged from the upstream package; they are only re-zipped with "
                    f"`package.json` at the zip root so the VRChat Creator Companion can install them. "
                    f"See the license files inside the package."
                )
                if dry_run:
                    log(f"    [dry-run] would publish {tag_out}: {zip_path.name} ({zip_path.stat().st_size} bytes)")
                    continue
                gh("release", "create", tag_out, str(zip_path), str(json_path), "--repo", repo,
                   "--title", f"{src['package']} {version}", "--notes", notes)
                own_tags.add(tag_out)
                log(f"    published {tag_out}")


# --------------------------------------------------------------------------- listing
def collect_entries(cfg: dict, repo: str) -> dict[str, dict[str, dict]]:
    """package name -> version -> listing entry, from this repo's releases."""
    packages: dict[str, dict[str, dict]] = {}
    wanted = {s["package"] for s in cfg["sources"]}
    for rel in api_get_all(f"/repos/{repo}/releases"):
        if rel["draft"] or rel["prerelease"]:
            continue
        assets = {a["name"]: a for a in rel["assets"]}
        for name, asset in assets.items():
            if not name.endswith(".package.json"):
                continue
            stem = name[: -len(".package.json")]
            zip_asset = assets.get(stem + ".zip")
            if not zip_asset:
                continue
            entry = json.loads(http_get(asset["browser_download_url"], "application/octet-stream"))
            if entry.get("name") not in wanted:
                continue
            entry["url"] = zip_asset["browser_download_url"]
            packages.setdefault(entry["name"], {})[entry["version"]] = entry
    return packages


def _clean_entry(entry: dict, url: str) -> dict:
    entry = dict(entry)
    entry["url"] = url
    return entry


def collect_github_repo(repo: str) -> dict[str, dict[str, dict]]:
    """Packages published by another repo's releases (package.json + .zip assets), like the official template."""
    out: dict[str, dict[str, dict]] = {}
    for rel in api_get_all(f"/repos/{repo}/releases"):
        if rel["draft"]:
            continue
        assets = {a["name"]: a for a in rel["assets"]}
        manifest = assets.get("package.json")
        zips = [a for n, a in assets.items() if n.endswith(".zip")]
        if not manifest or not zips:
            continue
        entry = json.loads(http_get(manifest["browser_download_url"], "application/octet-stream"))
        zip_asset = next((a for a in zips if a["name"].startswith(entry["name"])), zips[0])
        out.setdefault(entry["name"], {})[entry["version"]] = _clean_entry(entry, zip_asset["browser_download_url"])
    return out


def collect_zip_urls(name: str, urls: list[str]) -> dict[str, dict[str, dict]]:
    """Packages given as plain zip URLs: read package.json from inside each zip and hash it."""
    out: dict[str, dict[str, dict]] = {}
    for url in urls:
        data = http_get(url, "application/octet-stream")
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            entry = json.loads(zf.read("package.json"))
        if entry.get("name") != name:
            raise ValueError(f"{url}: package.json name {entry.get('name')!r} != {name!r}")
        entry["zipSHA256"] = hashlib.sha256(data).hexdigest()
        out.setdefault(name, {})[entry["version"]] = _clean_entry(entry, url)
    return out


def collect_passthrough(cfg: dict) -> dict[str, dict[str, dict]]:
    """Packages that are listed as-is (not mirrored): `githubRepos` and `packages` in sources.json."""
    merged: dict[str, dict[str, dict]] = {}
    found = [collect_github_repo(r) for r in cfg.get("githubRepos", [])]
    found += [collect_zip_urls(p["name"], p["releases"]) for p in cfg.get("packages", [])]
    for part in found:
        for name, versions in part.items():
            merged.setdefault(name, {}).update(versions)
    return merged


def render_listing(cfg: dict, packages: dict[str, dict[str, dict]]) -> dict:
    meta = cfg["listing"]
    out = {
        "name": meta["name"],
        "id": meta["id"],
        "url": meta["url"],
        "author": meta["author"]["name"],
        "packages": {},
    }
    for name in sorted(packages):
        versions = packages[name]
        ordered = {v: versions[v] for v in sorted(versions, key=version_key, reverse=True)}
        out["packages"][name] = {"versions": ordered}
    return out


# ---- Scriban-subset renderer: lets us reuse the official template's Website/ files unchanged.
_TAG = re.compile(r"\{\{(~?)\s*(.*?)\s*(~?)\}\}", re.S)


def _tokenize(src: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    pos = 0
    trim_next = False
    for m in _TAG.finditer(src):
        text = src[pos:m.start()]
        if trim_next:
            text = text.lstrip()
        if m.group(1):
            text = text.rstrip()
        if text:
            out.append(("text", text))
        out.append(("tag", m.group(2).strip().rstrip(";").strip()))
        trim_next = bool(m.group(3))
        pos = m.end()
    tail = src[pos:]
    out.append(("text", tail.lstrip() if trim_next else tail))
    return out


def _parse(tokens, i=0, stop=False):
    """-> (nodes, next_index). Nodes: ('text',s) ('expr',s) ('if',cond,body) ('for',var,expr,body)."""
    nodes = []
    while i < len(tokens):
        kind, val = tokens[i]
        if kind == "text":
            nodes.append(("text", val))
        elif val == "end":
            if stop:
                return nodes, i
            raise ValueError("unexpected {{ end }}")
        elif val.startswith("if ") and ";" in val:
            nodes.append(("inline_if", val))  # {{ if a; a; else; "b"; end; }}
        elif val.startswith("if "):
            body, j = _parse(tokens, i + 1, True)
            nodes.append(("if", val[3:].strip(), body))
            i = j
        elif val.startswith("for "):
            m = re.match(r"for\s+(\w+)\s+in\s+([\w.]+)$", val)
            body, j = _parse(tokens, i + 1, True)
            nodes.append(("for", m.group(1), m.group(2), body))
            i = j
        else:
            nodes.append(("expr", val))
        i += 1
    return nodes, i


def _lookup(path: str, ctx: dict):
    if len(path) >= 2 and path[0] == path[-1] == '"':
        return path[1:-1]
    cur = ctx
    for part in path.split("."):
        cur = cur.get(part) if isinstance(cur, dict) else None
        if cur is None:
            return None
    return cur


def _render(nodes, ctx: dict, esc) -> str:
    out = []
    for n in nodes:
        if n[0] == "text":
            out.append(n[1])
        elif n[0] == "expr":
            v = _lookup(n[1], ctx)
            out.append("" if v is None else esc(str(v)))
        elif n[0] == "inline_if":
            parts = [p.strip() for p in n[1].split(";") if p.strip()]
            cond, then = parts[0][3:].strip(), parts[1]
            other = parts[3] if len(parts) > 4 and parts[2] == "else" else None
            pick = then if _lookup(cond, ctx) else other
            v = _lookup(pick, ctx) if pick else None
            out.append("" if v is None else esc(str(v)))
        elif n[0] == "if":
            if _lookup(n[1], ctx):
                out.append(_render(n[2], ctx, esc))
        elif n[0] == "for":
            for item in _lookup(n[2], ctx) or []:
                out.append(_render(n[3], {**ctx, n[1]: item}, esc))
    return "".join(out)


def render_template(src: str, ctx: dict, esc) -> str:
    nodes, _ = _parse(_tokenize(src))
    return _render(nodes, ctx, esc)


def _js_escape(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)[1:-1].replace("</", "<\\/")


def template_context(cfg: dict, listing: dict) -> dict:
    meta = cfg["listing"]
    base = meta["url"].rsplit("/", 1)[0] + "/"
    banner = meta.get("bannerUrl")
    info = meta.get("infoLink") or {}
    pkgs = []
    for name, pkg in listing["packages"].items():
        e = next(iter(pkg["versions"].values()))  # newest
        author = e.get("author") or {}
        pkgs.append({
            "Name": name, "DisplayName": e.get("displayName") or name,
            "Description": e.get("description", ""), "Version": e["version"],
            "Type": e.get("type", "Package"), "ZipUrl": e.get("url", ""),
            "Author": {"Name": author.get("name", ""), "Url": author.get("url", "")},
            "Dependencies": [{"Name": k, "Version": v} for k, v in (e.get("vpmDependencies") or {}).items()],
            "Keywords": e.get("keywords", []),
            "License": e.get("license", ""), "LicensesUrl": e.get("licensesUrl", ""),
        })
    return {
        "listingInfo": {
            "Name": meta["name"], "Description": meta.get("description", ""), "Url": meta["url"],
            "Author": {"Name": meta["author"]["name"], "Url": meta["author"].get("url", ""),
                       "Email": meta["author"].get("email", "")},
            "InfoLink": {"Url": info.get("url", ""), "Text": info.get("text", "")},
            "BannerImage": banner or "", "BannerImageUrl": urllib.parse.urljoin(base, banner) if banner else "",
        },
        "packages": pkgs,
    }


def build_site(cfg: dict, listing: dict, out: Path, website: Path) -> None:
    """Copy `website` to `out`, rendering index.html and app.js from their templates."""
    ctx = template_context(cfg, listing)
    shutil.copytree(website, out, dirs_exist_ok=True)
    renderers = {"index.html": html.escape, "app.js": _js_escape}
    for name, esc in renderers.items():
        src = (website / name).read_text("utf-8")
        text = render_template(src, ctx, esc)
        if name == "index.html":
            # the official template hardcodes its own listing URL in the package-info dialog
            text = text.replace("https://vrchat-community.github.io/template-package-listing/index.json",
                                html.escape(ctx["listingInfo"]["Url"]))
            text = text.replace("<title>VCC Listing</title>", f"<title>{html.escape(cfg['listing']['name'])}</title>")
        (out / name).write_text(text, "utf-8")


def cmd_listing(cfg: dict, repo: str, out: Path) -> None:
    packages = collect_entries(cfg, repo)
    for name, versions in collect_passthrough(cfg).items():
        packages.setdefault(name, {}).update(versions)
    listing = render_listing(cfg, packages)
    out.mkdir(parents=True, exist_ok=True)
    (out / "index.json").write_text(json.dumps(listing, indent=2, ensure_ascii=False) + "\n", "utf-8")
    build_site(cfg, listing, out, ROOT / "Website")
    (out / ".nojekyll").write_text("")
    n = sum(len(p["versions"]) for p in listing["packages"].values())
    log(f"wrote {out}/index.json with {len(listing['packages'])} package(s), {n} version(s)")


# --------------------------------------------------------------------------- cli
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", type=Path, default=ROOT / "sources.json")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("sync", help="mirror new upstream releases as releases of this repo")
    s.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"), help="owner/name of this repo")
    s.add_argument("--dry-run", action="store_true")

    l = sub.add_parser("listing", help="write index.json + index.html from this repo's releases")
    l.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"))
    l.add_argument("--out", type=Path, default=ROOT / "site")

    p = sub.add_parser("package", help="zip a local package folder (for testing)")
    p.add_argument("dir", type=Path)
    p.add_argument("--out", type=Path, default=ROOT / "dist")

    a = ap.parse_args(argv)
    cfg = json.loads(a.config.read_text("utf-8"))
    if a.cmd == "package":
        manifest = json.loads((a.dir / "package.json").read_text("utf-8"))
        z, j, v = build_version(a.dir, a.out, manifest["name"], None)
        log(f"{z} ({z.stat().st_size} bytes)\n{j}")
        return 0
    if not a.repo:
        ap.error("--repo (or GITHUB_REPOSITORY) is required")
    if a.cmd == "sync":
        sync(cfg, a.repo, a.dry_run)
    else:
        cmd_listing(cfg, a.repo, a.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
