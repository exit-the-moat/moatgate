import pytest
import yaml

from drawbridge.control.inventory import fake_inventory
from drawbridge.plugins.manifest import Manifest, ManifestError, load_manifest

from conftest import FIXTURES


def base():
    return yaml.safe_load((FIXTURES / "plugins" / "fake-chat" / "drawbridge.yaml").read_text())


def test_fixture_manifests_load():
    for d in (FIXTURES / "plugins").iterdir():
        m = load_manifest(d / "drawbridge.yaml")
        assert m.id == d.name


@pytest.mark.parametrize("patch, msg", [
    ({"id": "Bad_ID"}, "id must be"),
    ({"version": "1.0"}, "semver"),
    ({"modality": "chat", "api": ["POST /v1/audio/speech"]}, "does not belong"),
    ({"requires": {"plugin_api": 99}}, "plugin_api 99"),
    ({"schema": 2}, "unsupported manifest schema"),
    ({"topologies": [{"name": "x", "cards": 1, "links": "required"}]}, "links: required"),
    ({"unknown_field": 1}, "Extra inputs"),
])
def test_manifest_rejects(tmp_path, patch, msg):
    d = base()
    d.update(patch)
    p = tmp_path / "drawbridge.yaml"
    p.write_text(yaml.safe_dump(d))
    with pytest.raises(ManifestError) as e:
        load_manifest(p)
    assert msg in str(e.value)


def test_greedy_flag():
    assert Manifest.model_validate(base()).greedy_only


def test_inventory_groups():
    inv = fake_inventory(4)
    assert inv.linked(0, 1) and inv.linked(2, 3) and not inv.linked(1, 2)
    assert inv.reset_group(1) == [0, 1]
    assert not inv.connected([1, 2])
    ring = fake_inventory(4, "0-1,1-2,2-3,3-0")
    assert ring.connected([0, 1, 2, 3]) and ring.reset_group(2) == [0, 1, 2, 3]
    assert fake_inventory(1).links == []
