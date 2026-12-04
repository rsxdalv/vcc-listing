# rsxdalv's VPM listing

Unofficial [VPM](https://vcc.docs.vrchat.com/vpm/repos) listing for the VRChat Creator Companion (VCC).
It currently mirrors **[AI Game Developer / Unity-MCP](https://github.com/ivanmurzak/unity-mcp)** (`com.ivanmurzak.unity.mcp`).

## Install (one click)

Open **https://rsxdalv.github.io/vcc-listing/** and press **Add to VRChat Creator Companion**.
(GitHub strips `vcc://` links from READMEs, so the button lives on that page.)

Manual alternative: VCC → *Settings* → *Packages* → *Add Repository* → paste
`https://rsxdalv.github.io/vcc-listing/index.json`.

Then open a project in VCC, find *AI Game Developer — MCP* under *Manage Project* and add it.

## How it works

Upstream only publishes a Unity `.tgz` and a `.unitypackage`, which VCC can't consume. A daily GitHub Actions
workflow therefore:

1. looks at the newest `keepVersions` upstream releases whose tag matches `tagPattern` (see `sources.json`),
2. downloads the signed upstream `.tgz` (falls back to the tag's source tarball),
3. re-zips the package folder **unchanged** with `package.json` at the zip root (reproducible zip, SHA-256 recorded),
4. publishes the zip + a `package.json` as a release of *this* repo (`<package>-<version>`),
5. regenerates `index.json` and the landing page from this repo's releases and deploys them to GitHub Pages.

No third-party build action is used: everything is `scripts/build_listing.py` (standard-library Python) plus
first-party `actions/*`.

## Landing page

The page is the official template's `Website/` folder, unchanged apart from the Fluent UI version being pinned.
`scripts/build_listing.py` fills in its `{{ ... }}` placeholders (a small built-in renderer, no extra tools). Edit
`Website/styles.css`, swap `Website/banner.png`, or change the name/description/banner in `sources.json` → `listing`.

## One-time setup

- Repo **Settings → Pages → Source: GitHub Actions**.
- Repo **Settings → Actions → General → Workflow permissions**: allow the workflow to create releases
  (the workflow requests `contents: write` itself, but an org/repo policy can cap it at read-only).
- Run the **Build VPM listing** workflow once (*Actions* tab → *Run workflow*) to publish the first versions.
- GitHub pauses scheduled workflows after 60 days without repo activity; re-enable or push a commit if that happens.

## Adding another package

Add an entry to `sources.json` → `sources` (`upstream` repo, `package` name, `path` to the package folder inside the
repo, `tagPattern`) and push. Local checks:

```bash
python -I -m unittest discover -s tests
python scripts/build_listing.py package path/to/package/folder   # builds dist/*.zip locally
```

## Licensing / disclaimer

Mirrored packages keep their own licenses and notices (Unity-MCP is Apache-2.0 and vendors some PolyForm Shield 1.0.0
code; see the license files inside the package). This listing is not affiliated with or endorsed by the package
authors or VRChat.
