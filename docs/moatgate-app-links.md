# moatgate.app: proposed subdomains and redirects

Proposal for the maintainer (nothing is set up yet; repos stay private). `moatgate.app` is a pointer only:
everything Moatgate downloads from it is checked the same way as before (the index by its minisign signature,
plugin code by commit + tree hash, images by digest). If the domain or a redirect breaks or is hijacked, the worst case
is "no update found", never "untrusted code accepted"; Moatgate then falls back to the GitHub raw URL.

## `.app` constraints

`.app` is on the HSTS preload list: browsers only connect over HTTPS, so every name below needs a valid TLS
certificate (also for plain redirects). Moatgate's own clients (httpx, curl in the host helper) use HTTPS anyway.
Use 301/302 redirects that keep the path. Redirect targets on `raw.githubusercontent.com` only work once the
repos are public.

## Proposed names

| Name | Points to | Used by |
|---|---|---|
| `moatgate.app` | the project page: the `moatgate` repo README for now (later a small landing page) | UI "About", README, video descriptions |
| `index.moatgate.app` | `https://raw.githubusercontent.com/exit-the-moat/moatgate-index/main/` (path kept: `/index.json`, `/index.json.minisig`) | Moatgate's plugin store and updater (default index URL), host helper |
| `docs.moatgate.app` | the `moatgate` repo's `docs/` (or a docs site later) | UI links, README |
| `get.moatgate.app` | `https://raw.githubusercontent.com/exit-the-moat/moatgate/main/deploy/install.sh` | install instructions (`curl -fsSL https://get.moatgate.app \| less` to read first) |
| `plugins.moatgate.app` (optional) | a browsable plugin list (rendered from `index.json`) | humans; Moatgate itself reads `index.json` |

Not proposed: an image registry alias. `ghcr.io/exit-the-moat/moatgate@sha256:...` stays as is: the updater pins
digests, and a vanity registry name would add a moving part without adding trust.

## What Moatgate does with it (implemented)

- Index (and with it the updater's release list): `MOATGATE_INDEX_URL` is a comma-separated list of mirrors, tried in
  order; the first index that downloads **and** verifies wins. Default:
  `https://index.moatgate.app`, then `https://raw.githubusercontent.com/exit-the-moat/moatgate-index/main`.
- Rollback protection: an index signed on an earlier date than the cached one is refused (date from the trusted
  comment), so a stale mirror can't serve an old index.
- Host helper: same mirror list and default (`--index-url URL[,URL...]`); `install.sh` installs the shipped index
  public key by default.
- Links shown in the UI (`/api/health` -> `links`): `MOATGATE_LINK_HOME`, `_DOCS`, `_SOURCE`, `_INDEX`; defaults
  `https://moatgate.app`, `https://docs.moatgate.app`, the GitHub repo, `https://index.moatgate.app`.
