# lncrawl + FlareSolverr on Proxmox

`lncrawl-flaresolverr.sh` makes [lightnovel-crawler](https://github.com/lncrawl/lightnovel-crawler)
(lncrawl) use a [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr)-compatible service
for Cloudflare-protected sources. It is meant for lncrawl running as an **OCI-image container on
Proxmox VE**, and it runs on the Proxmox host.

lncrawl has no FlareSolverr support of its own: the request was declined in
[lncrawl/lightnovel-crawler#3111](https://github.com/lncrawl/lightnovel-crawler/issues/3111).
lncrawl drives a browser inside its own container instead. This script plugs a solver running
elsewhere into lncrawl's existing extension points, without editing any lncrawl file.

Written against lncrawl 4.14.0. Tested with Solverr, a Camoufox-based FlareSolverr replacement.
It should work with stock FlareSolverr too, but that hasn't been tested.

## Why you might want it

- The browser runs in the solver's container instead of in lncrawl's. A headless browser
  inside lncrawl's container uses a lot of memory.
- Some sites challenge lncrawl's own requests but let a real browser straight through, without
  any challenge. lncrawl's design needs a clearance cookie from the browser and then fetches
  pages itself, so on those sites it fails with
  `... finished without a clearance cookie`. The script also lets the solver fetch such pages
  itself (see [the managed tier](#2-the-managed-tier-pages-fetched-by-the-solver)).

## Quick start

On the Proxmox host, with the lncrawl container running:

```bash
# Install the patch, write the settings and restart the container
./lncrawl-flaresolverr.sh install --vmid 120 --url http://192.168.1.20:8191

# Check it: shows the solver's User-Agent and whether a clearance came back
./lncrawl-flaresolverr.sh test --vmid 120

# Put the patch back automatically after image updates
./lncrawl-flaresolverr.sh hook-on --vmid 120
```

Replace `120` with your container's ID and the URL with your solver's address. Use the
address the *container* can reach: a hostname that only resolves on your PC won't work.

`hook-on` needs the `local` storage to allow the **Snippets** content type (Datacenter →
Storage → local → Content). The other commands:

| Command | What it does |
|---|---|
| `status --vmid ID` | Whether lncrawl picks up the patch, its settings, and whether the hook is on |
| `remove --vmid ID` | Removes the patch and restarts; keeps the settings file |
| `hook-off --vmid ID` | Unregisters the hookscript |

Add `--no-restart` to `install` or `remove` to restart the container yourself later.

## How it works

### Getting the patch into the container

An OCI-image container gets a fresh root filesystem with every image update, so anything
installed inside it disappears. Only lncrawl's data volume (`/data` in the official image)
survives. So:

1. `install` copies a small Python module, `lncrawl_flaresolverr.py`, into the container's
   virtualenv `site-packages`. Next to it goes a one-line `lncrawl_flaresolverr.pth` file.
   Python runs `.pth` lines whenever the interpreter starts, so the module loads with lncrawl.
2. The module installs an import hook and waits. When lncrawl imports
   `lncrawl.services.scraper`, the hook adjusts `ScraperService` right after it loads. No
   lncrawl file on disk is changed.
3. The settings go to `flaresolverr.json` on the data volume, which updates keep.
4. `install` restarts the container so lncrawl starts with the patch.

`hook-on` registers the script as the container's Proxmox
[hookscript](https://pve.proxmox.com/pve-docs/pct.1.html). On every container start it checks
whether the patch files are still there. If an image update removed them, it reinstalls them
using the existing `flaresolverr.json` and restarts the container once. A start that finds the
patch in place does nothing. The hook works in the background, because Proxmox holds the
container lock while hookscripts run.

`hook-on` copies the script to `/var/lib/vz/snippets/`. After you change the script, run
`hook-on` again so the hook uses the new copy.

### 1. The solver: clearance cookies

lncrawl's scraper (the `scraper` package bundled with it) normally drives a local Firefox
or Chromium when a site answers with a challenge. It keeps the clearance cookie the browser
earns, then fetches pages itself with that cookie. The scraper has an escape hatch for other
solvers, `scraper.browser.CallableSolver`. The patch replaces `ScraperService._build_solver`
so it returns one of those, which calls the solver's `/v1` API with `request.get`.

A Cloudflare clearance is bound to the IP address, the User-Agent and the TLS fingerprint
that earned it. That has three consequences:

- **IP address:** the solver has to reach the internet through the same public address as
  lncrawl. Two containers on the same home network normally do. If lncrawl uses proxies, the
  proxy is passed on to the solver.
- **User-Agent:** lncrawl sends the solver's exact User-Agent with the cookie.
- **TLS fingerprint:** lncrawl's requests have to look like the same browser the solver
  drives: Chrome for stock FlareSolverr, Firefox for Camoufox-based services such as Solverr.
  The `impersonation` setting controls this. With `auto`, the module asks the service when
  lncrawl starts, then follows the User-Agent each solve actually returns.

This is also why the solver *replaces* lncrawl's built-in browser instead of acting as a
fallback: lncrawl picks a single fingerprint from its solver, and two browsers would
contradict each other.

Solves send `forceBrowser: true`. Solverr otherwise answers from a fast HTTP tier, which
returns the page but never earns a `cf_clearance` cookie. Stock FlareSolverr should ignore
the field.

### 2. The managed tier: pages fetched by the solver

The scraper climbs a ladder of methods, cheapest first: plain requests, then a clearance from
the browser, then an optional last rung called **managed**, which hands the request to an
outside service and uses the page it returns. lncrawl never sets that last rung up. The patch
fills it in through `ScraperService._crawl_config`, using the solver's `request.get`.

This covers sites that challenge lncrawl but not a real browser. On those, no clearance cookie
is ever issued, so the solver has nothing to hand back. The managed tier takes the page the
solver fetched instead. The first request to such a site after a restart is slow: the
clearance attempt has to fail first, which took about 45s against a live site. After that,
lncrawl remembers to use the managed tier for that site.

Limits:

- Only `GET` requests go through the managed tier.
- The page comes back as text, so binary downloads (images) can't use it. They usually aren't
  challenged anyway.
- It is left out of lncrawl's search, which queries many sources at once. Sending each of
  those through a browser would only make the search time out.

Set `"managed": false` to turn it off.

## Settings

`flaresolverr.json` on lncrawl's data volume (the `--data-dir` option, `/data` by default):

```json
{
  "enabled": true,
  "url": "http://192.168.1.20:8191",
  "impersonation": "auto",
  "managed": true
}
```

| Key | Meaning |
|---|---|
| `enabled` | `false` makes lncrawl use its built-in browser solver again |
| `url` | The solver's address; `/v1` is added if missing |
| `impersonation` | `auto`, `chrome` or `firefox` (see above) |
| `managed` | Use the solver as the last-resort managed tier |

Edit the file and restart the container to apply changes. `install --url ...` writes the file
again, resetting it to these defaults with the new URL. `install` without `--url`, which is
what the hook runs, leaves it alone. The environment variables `FLARESOLVERR_URL` and
`FLARESOLVERR_ENABLED` override the file.

## Checking it works

The module logs through lncrawl's logging. The first time lncrawl needs a solver, lncrawl's
console shows:

```
Cloudflare challenges go to http://192.168.1.20:8191/v1 (lncrawl impersonates firefox)
```

After that, each challenge shows `solved <site> with flaresolverr`, and each page the solver
fetches shows `FlareSolverr answered <url> in <n>s`. You can also watch the request history
in the solver's own web interface, if it has one.

If an lncrawl update renames the parts the patch hooks into, the module logs a warning and
lncrawl falls back to its built-in solver. `status` shows `"patched": false` in that case.

## Requirements

- Proxmox VE with lncrawl as an OCI-image container, from the official image: the virtualenv
  at `/app/.venv`, lncrawl in `/app`.
- A FlareSolverr-compatible service reachable from that container.
- Run as root on the Proxmox host: the script uses `pct exec`, `pct push` and `pct reboot`.
