# TEST keys: not for real use

`test-index.key` is an **unencrypted test secret key** in Drawbridge's own test format (not a minisign secret key).
It signs the fixture index under `tests/fixtures/index/` so the tests can check minisign verification. It protects
nothing. The real index key is made with the minisign CLI and stays offline with the maintainer.
