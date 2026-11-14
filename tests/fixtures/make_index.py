"""Regenerate the signed fixture index (tests/fixtures/index) with the TEST key. Run from the repo root:

    .venv/Scripts/python tests/fixtures/make_index.py
"""

import json
from pathlib import Path

from drawbridge.minisign import generate_test_keypair, sign
from drawbridge.store.fetch import manifest_sha256, tree_hash_dir

ROOT = Path(__file__).resolve().parent
KEYS = ROOT.parent / "keys"
OUT = ROOT / "index"


def main() -> None:
    OUT.mkdir(exist_ok=True)
    sec = KEYS / "test-index.key"
    if not sec.exists():
        pub, s = generate_test_keypair()
        sec.write_text(s)
        (OUT / "test-index.pub").write_text(pub)
    src = ROOT / "plugin-sources" / "fake-echo"
    index = {
        "schema": 1,
        "generated": "fixture",
        "plugins": [{
            "id": "fake-echo", "name": "Fake echo chat", "summary": "store fixture", "modality": "chat",
            "repo": "https://example.invalid/drawbridge-plugin-fake-echo", "maintainer": "tests",
            "trust": "community", "code_licence": "Apache-2.0",
            "models": [],
            "releases": [{
                "version": "1.1.0", "tag": "v1.1.0", "commit": None,
                "tree_sha256": tree_hash_dir(src), "manifest_sha256": manifest_sha256(src / "drawbridge.yaml"),
                "plugin_api": 1, "drawbridge": ">=0.1", "runtime": "none", "boards": [],
                "topologies": [{"name": "1card", "cards": 1, "card_dram_gb": "unmeasured",
                                "host_ram_gb": "unmeasured"},
                               {"name": "cpu", "cards": 0, "host_ram_gb": 1}],
                "artifacts": [], "yanked": False,
            }, {"version": "1.0.0", "commit": None, "plugin_api": 1, "topologies": [], "yanked": True}],
        }, {
            "id": "big-moe", "name": "Big MoE (fixture)", "summary": "needs 4 linked cards", "modality": "chat",
            "repo": "https://example.invalid/big", "maintainer": "tests", "trust": "experimental",
            "models": [{"repo": "test-org/big", "size_gb": 300, "licence": "test"}],
            "releases": [{"version": "0.1.0", "commit": None, "plugin_api": 1, "boards": ["p150a"],
                          "topologies": [{"name": "4card", "cards": 4, "links": "required", "host_ram_gb": 200}]}],
        }],
        "boards": {"p150a": {"usable_dram_gb": 33.9, "source": "Episode 0 measurement"}},
        "releases": [
            {"version": "0.2.0", "image_digest": "sha256:" + "a" * 64, "plugin_api_min": 0, "plugin_api_max": 1,
             "changelog_url": "https://example.invalid/changelog", "date": "2026-11-20"},
            {"version": "0.2.1-bad", "image_digest": "sha256:" + "b" * 64, "plugin_api_min": 1, "plugin_api_max": 2,
             "date": "2026-11-21"},
        ],
    }
    raw = json.dumps(index, indent=2).encode()
    (OUT / "index.json").write_bytes(raw)
    (OUT / "index.json.minisig").write_text(sign(raw, sec.read_text(), "timestamp:0\tfile:index.json"))
    print("wrote", OUT)


if __name__ == "__main__":
    main()
