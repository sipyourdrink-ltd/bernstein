"""PWA (Progressive Web App) helpers for the Bernstein operator GUI.

This module ships the four assets needed to turn the Vite SPA into an
installable PWA:

* a web app manifest (``manifest.webmanifest``)
* a service worker (``sw.js``) using a stale-while-revalidate strategy
* an offline fallback page (``offline.html``)
* the app icon set (:data:`ICON_FILES`), vendored from the studio design
  system into ``web/public`` and copied into the bundle root by Vite

It also exposes:

* :func:`new_auth_token` - generate a short-lived, URL-safe bearer token
  for the QR onboarding flow
* :func:`new_passphrase` - generate a 6-word diceware passphrase from a
  small embedded wordlist
* :func:`build_manifest` - pure function returning the manifest dict (so
  it is easy to snapshot-test)

The helpers stay pure: no FastAPI imports, no network. The mount-time
wiring lives in :mod:`bernstein.gui`.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from typing import Any

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Default PWA application name (shown under the home-screen icon).
APP_NAME = "Bernstein"

#: Default short name (used when the home-screen has limited width).
APP_SHORT_NAME = "Bernstein"

#: Default theme colour (the dark studio page ground, ``--syd-page``).
THEME_COLOR = "#0D1117"

#: Default background colour for the splash screen (``--syd-page``, dark).
BACKGROUND_COLOR = "#0D1117"

#: App icons served from the bundle root under ``/ui/``, with their media
#: types. The files come from ``sipyourdrink-ltd/design``
#: (``v1/banners/bernstein/``), pinned in ``design.lock.json``.
ICON_FILES: dict[str, str] = {
    "favicon.svg": "image/svg+xml",
    "favicon.ico": "image/x-icon",
    "favicon-16.png": "image/png",
    "favicon-32.png": "image/png",
    "favicon-180.png": "image/png",
    "favicon-512.png": "image/png",
}

#: Manifest start URL - opens directly into the operator dashboard.
START_URL = "/ui/"

#: Manifest scope - every page below ``/ui/`` is part of the app.
SCOPE = "/ui/"

#: Default auth token byte length. 32 random bytes -> ~43-char URL-safe
#: token (per :func:`secrets.token_urlsafe`).
AUTH_TOKEN_BYTES = 32

#: Default passphrase word count. Six words from a 256-word list yields
#: 48 bits of entropy - comparable to a strong human-readable password
#: and trivially typeable on a phone keyboard.
PASSPHRASE_WORDS = 6

#: Embedded mini-diceware wordlist. Kept short and lowercase ASCII so
#: the passphrase types cleanly on any mobile keyboard without shifting
#: or autocorrect surprises. 256 entries (8 bits per word).
DICEWARE_WORDS: tuple[str, ...] = (
    "amber",
    "anchor",
    "apple",
    "arrow",
    "atlas",
    "aurora",
    "autumn",
    "azure",
    "bacon",
    "badge",
    "bagel",
    "bamboo",
    "banjo",
    "basil",
    "beacon",
    "bear",
    "berry",
    "birch",
    "bison",
    "blaze",
    "bloom",
    "blossom",
    "bolt",
    "bonus",
    "boots",
    "border",
    "bossa",
    "boulder",
    "bowtie",
    "branch",
    "brass",
    "bravo",
    "breeze",
    "bridge",
    "bright",
    "bronze",
    "brook",
    "buffer",
    "bugle",
    "bumper",
    "bundle",
    "butter",
    "cabin",
    "cable",
    "cactus",
    "candle",
    "canoe",
    "canyon",
    "carbon",
    "carrot",
    "castle",
    "catnip",
    "cedar",
    "cello",
    "champ",
    "chant",
    "cherry",
    "chess",
    "chime",
    "circle",
    "citrus",
    "clamp",
    "clay",
    "clever",
    "cliff",
    "clover",
    "cobalt",
    "cocoa",
    "comet",
    "coral",
    "cosmic",
    "cotton",
    "coyote",
    "cozy",
    "crane",
    "creek",
    "crisp",
    "cronos",
    "crown",
    "crystal",
    "cubic",
    "cumin",
    "cypress",
    "daisy",
    "dawn",
    "delta",
    "diamond",
    "dolphin",
    "donut",
    "drift",
    "dunes",
    "dynamo",
    "eagle",
    "earth",
    "ebony",
    "echo",
    "eclipse",
    "edge",
    "elder",
    "elf",
    "ember",
    "emerald",
    "ember2",
    "epoch",
    "ether",
    "etna",
    "evening",
    "fable",
    "falcon",
    "felt",
    "fern",
    "fiber",
    "fiddle",
    "field",
    "finch",
    "firefly",
    "fjord",
    "flame",
    "flax",
    "fleece",
    "flint",
    "flora",
    "foam",
    "fog",
    "forest",
    "forge",
    "fox",
    "frost",
    "galaxy",
    "garnet",
    "geyser",
    "ginger",
    "glacier",
    "glade",
    "glass",
    "glide",
    "glow",
    "gnome",
    "golden",
    "granite",
    "grape",
    "graphite",
    "grasp",
    "grasshop",
    "gravel",
    "grizzly",
    "groove",
    "harbor",
    "harvest",
    "haven",
    "hawk",
    "hazel",
    "helix",
    "heron",
    "hibis",
    "hickory",
    "hill",
    "honey",
    "horizon",
    "hum",
    "iceberg",
    "indigo",
    "iris",
    "ivy",
    "jade",
    "jasmine",
    "jazz",
    "jewel",
    "juniper",
    "kayak",
    "kelp",
    "kestrel",
    "kettle",
    "knight",
    "koi",
    "lake",
    "lantern",
    "lattice",
    "lava",
    "lemon",
    "leopard",
    "lily",
    "linden",
    "lion",
    "lizard",
    "lobster",
    "locust",
    "loop",
    "lotus",
    "lumen",
    "lumber",
    "lupine",
    "lyric",
    "macaw",
    "mango",
    "maple",
    "marble",
    "mark",
    "marlin",
    "marmot",
    "meadow",
    "melody",
    "merlin",
    "mesa",
    "metric",
    "mica",
    "midnight",
    "millet",
    "mint",
    "mist",
    "moon",
    "moose",
    "mosaic",
    "mountain",
    "mulberry",
    "muse",
    "nebula",
    "needle",
    "nest",
    "nettle",
    "newt",
    "nimbus",
    "noble",
    "nomad",
    "north",
    "nova",
    "nutmeg",
    "oak",
    "oasis",
    "ocean",
    "ochre",
    "ocelot",
    "olive",
    "onyx",
    "opal",
    "orca",
    "orchid",
    "orion",
    "otter",
    "owl",
    "oxide",
    "paddle",
    "panda",
    "pansy",
    "papaya",
    "parchment",
    "parrot",
    "pearl",
    "pebble",
    "penguin",
    "petunia",
    "pewter",
    "phoenix",
    "pine",
    "pioneer",
    "plover",
    "plum",
    "polar",
    "poplar",
    "poppy",
    "prairie",
    "prism",
    "puffin",
    "quartz",
)


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def build_manifest(
    *,
    name: str = APP_NAME,
    short_name: str = APP_SHORT_NAME,
    theme_color: str = THEME_COLOR,
    background_color: str = BACKGROUND_COLOR,
    start_url: str = START_URL,
    scope: str = SCOPE,
) -> dict[str, Any]:
    """Return a deterministic web app manifest dict.

    The dict is stable across calls with the same arguments so it can be
    snapshot-tested with :mod:`syrupy`.

    Args:
        name: Application name.
        short_name: Short name shown under the home-screen icon.
        theme_color: Browser-chrome theme colour.
        background_color: Splash-screen background colour.
        start_url: URL the app opens on launch.
        scope: URL prefix that belongs to the app.

    Returns:
        A dict suitable for :func:`json.dumps`.
    """
    return {
        "name": name,
        "short_name": short_name,
        "description": "Bernstein operator dashboard - installable PWA.",
        "start_url": start_url,
        "scope": scope,
        "display": "standalone",
        "orientation": "any",
        "background_color": background_color,
        "theme_color": theme_color,
        "categories": ["developer", "productivity"],
        "lang": "en",
        # The PNGs are a full-bleed accent panel with the mark inside the
        # maskable safe zone (the inner 80 % circle), so a launcher may crop
        # them to any shape; the SVG is the same artwork at every size.
        "icons": [
            {
                "src": "/ui/favicon-180.png",
                "sizes": "180x180",
                "type": "image/png",
                "purpose": "any maskable",
            },
            {
                "src": "/ui/favicon-512.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any maskable",
            },
            {
                "src": "/ui/favicon.svg",
                "sizes": "any",
                "type": "image/svg+xml",
                "purpose": "any",
            },
        ],
    }


# ---------------------------------------------------------------------------
# Service worker source
# ---------------------------------------------------------------------------

# The service worker is deliberately small and dependency-free. It pre-caches
# the SPA shell on install, falls back to network for everything else, and
# serves the offline page when the network is unreachable. ``/api/projects``
# and ``/api/cost`` are cached stale-while-revalidate so the last fleet
# snapshot is available on a flaky connection.

SERVICE_WORKER_JS = """\
/* Bernstein PWA service worker.
 *
 * Cache strategy:
 *   - SHELL_CACHE       : pre-cached on install (index.html + offline.html
 *                         + manifest + icons). Cleared on activate when the
 *                         cache version bumps.
 *   - RUNTIME_CACHE     : populated lazily for /api/projects and /api/cost
 *                         on every successful network response (stale-while-
 *                         revalidate); served from cache on offline failure.
 *
 * The version string is bumped by build pipelines (or hand-edited) when the
 * shell changes. Bumping forces a full re-cache on next activation.
 */
const VERSION = 'bernstein-pwa-v2';
const SHELL_CACHE = VERSION + '-shell';
const RUNTIME_CACHE = VERSION + '-runtime';

const SHELL_ASSETS = [
  '/ui/',
  '/ui/index.html',
  '/ui/offline.html',
  '/ui/manifest.webmanifest',
  '/ui/favicon.svg',
  '/ui/favicon-180.png',
  '/ui/favicon-512.png',
];

const RUNTIME_PATHS = ['/api/projects', '/api/cost', '/api/v1/projects', '/api/v1/cost'];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(SHELL_CACHE).then((cache) => cache.addAll(SHELL_ASSETS)).then(() => self.skipWaiting()),
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => !k.startsWith(VERSION)).map((k) => caches.delete(k))),
    ).then(() => self.clients.claim()),
  );
});

function isRuntimePath(url) {
  for (const p of RUNTIME_PATHS) {
    if (url.pathname === p || url.pathname.startsWith(p + '/')) return true;
  }
  return false;
}

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);

  // Navigation requests: try network first, fall back to cached shell, then
  // to the offline page. This keeps the SPA fresh when online without
  // breaking it when the link is down.
  if (req.mode === 'navigate') {
    event.respondWith(
      fetch(req).catch(() =>
        caches.match('/ui/index.html').then((cached) => cached || caches.match('/ui/offline.html')),
      ),
    );
    return;
  }

  // Stale-while-revalidate for the small set of read-only API endpoints
  // the operator wants to glance at offline.
  if (isRuntimePath(url)) {
    event.respondWith(
      caches.open(RUNTIME_CACHE).then((cache) =>
        cache.match(req).then((cached) => {
          const network = fetch(req).then((resp) => {
            if (resp && resp.status === 200) cache.put(req, resp.clone());
            return resp;
          }).catch(() => cached);
          return cached || network;
        }),
      ),
    );
    return;
  }

  // Default: cache-first for shell assets, network for everything else.
  event.respondWith(
    caches.match(req).then((cached) => cached || fetch(req).catch(() => caches.match('/ui/offline.html'))),
  );
});
"""


OFFLINE_HTML = """\
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Offline - Bernstein</title>
<style>
  /* Studio tokens (sipyourdrink-ltd/design syd-tokens.css), inlined because
     this page must render with no network. */
  :root { color-scheme: light dark; --page: #FFFFFF; --surface: #F5F7F9; --ink: #1F242B;
    --muted: #5E646B; --edge: #82878C; }
  @media (prefers-color-scheme: dark) {
    :root { --page: #0D1117; --surface: #151A20; --ink: #E4E8ED; --muted: #A5ABB4; --edge: #646970; }
  }
  html, body { margin: 0; padding: 0; height: 100%; background: var(--page); color: var(--ink);
    font-family: Inter, system-ui, sans-serif; }
  body { display: grid; place-items: center; padding: 1.5rem; }
  .card { max-width: 28rem; border: 1px solid var(--edge); border-radius: 6px;
    background: var(--surface); padding: 1.5rem 1.75rem; }
  h1 { font-size: 20px; margin: 0 0 .5rem 0; }
  p { margin: .5rem 0 0 0; color: var(--muted); font-size: 16px; line-height: 1.5; }
  .meta { margin-top: 1.25rem; font-size: 12px; color: var(--muted);
    font-family: 'JetBrains Mono', ui-monospace, monospace; }
  button { margin-top: 1.25rem; appearance: none; border: 1px solid var(--edge);
    background: var(--page); color: var(--ink); padding: .55rem .9rem; border-radius: 6px;
    font: inherit; cursor: pointer; transition: border-color 120ms cubic-bezier(0.2, 0, 0, 1); }
  button:hover, button:focus-visible { border-color: var(--ink); }
  button:focus-visible { outline: 2px solid var(--ink); outline-offset: 2px; }
</style>
</head>
<body>
  <main class="card" role="alert">
    <h1>Offline</h1>
    <p>Bernstein could not reach the orchestrator. Your last cached fleet snapshot is still available.
       Open the app to view it.</p>
    <div class="meta">bernstein-pwa-v2</div>
    <button onclick="location.reload()">Retry</button>
  </main>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Auth token + passphrase
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AuthIssue:
    """A freshly-minted onboarding credential pair.

    Attributes:
        token: Long URL-safe bearer token (placed in the QR URL fragment).
        passphrase: Short, human-typeable diceware passphrase.
    """

    token: str
    passphrase: str


def new_auth_token(*, nbytes: int = AUTH_TOKEN_BYTES) -> str:
    """Generate a URL-safe bearer token.

    Args:
        nbytes: Number of random bytes to draw. Must be positive.

    Returns:
        A URL-safe token of approximately ``ceil(nbytes * 4/3)`` chars.

    Raises:
        ValueError: If ``nbytes`` is not positive.
    """
    if nbytes <= 0:
        raise ValueError("nbytes must be a positive integer")
    return secrets.token_urlsafe(nbytes)


def new_passphrase(*, words: int = PASSPHRASE_WORDS, wordlist: tuple[str, ...] = DICEWARE_WORDS) -> str:
    """Generate a diceware-style passphrase.

    Args:
        words: Number of words. Must be positive.
        wordlist: Pool to draw from. Must be non-empty.

    Returns:
        Hyphen-joined lowercase passphrase (e.g. ``"amber-bridge-cedar-..."``).

    Raises:
        ValueError: If ``words`` is not positive or ``wordlist`` is empty.
    """
    if words <= 0:
        raise ValueError("words must be a positive integer")
    if not wordlist:
        raise ValueError("wordlist must be non-empty")
    picks = [secrets.choice(wordlist) for _ in range(words)]
    return "-".join(picks)


def new_auth_issue(*, nbytes: int = AUTH_TOKEN_BYTES, words: int = PASSPHRASE_WORDS) -> AuthIssue:
    """Generate a paired auth token + passphrase.

    Args:
        nbytes: Token random byte length.
        words: Passphrase word count.

    Returns:
        An :class:`AuthIssue` with both credentials.
    """
    return AuthIssue(token=new_auth_token(nbytes=nbytes), passphrase=new_passphrase(words=words))


# ---------------------------------------------------------------------------
# URL composition
# ---------------------------------------------------------------------------


def compose_onboarding_url(base_url: str, token: str) -> str:
    """Compose the operator-facing QR URL.

    The token is placed in the URL fragment (``#t=<token>``) so it never
    leaves the client and never appears in webserver access logs.

    Args:
        base_url: Tunnel-published base URL (e.g.
            ``https://abc.trycloudflare.com``).
        token: Auth token from :func:`new_auth_token`.

    Returns:
        Full onboarding URL with the token in the fragment.
    """
    base = base_url.rstrip("/")
    return f"{base}/ui/#t={token}"
