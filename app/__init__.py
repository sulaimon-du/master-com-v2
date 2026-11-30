# The app version: the service worker's cache name falls back to it when the deploy commit is
# unknown (week 11 PWA). The project is not installed as a package (`package = false`), so it is
# kept here; tests/test_pwa.py checks it against pyproject.toml.
__version__ = "0.1.0"
