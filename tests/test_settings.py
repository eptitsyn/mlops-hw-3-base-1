import pytest
import yaml
from pydantic import ValidationError

from app import core


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    destination = tmp_path / "configs" / "config.yaml"
    destination.parent.mkdir()
    for source in (core.ROOT / "configs").glob("*.yaml"):
        (destination.parent / source.name).write_text(source.read_text())
    monkeypatch.setattr(core, "ROOT", tmp_path)
    return destination


def test_yaml_settings_shared_by_both_search_profiles(monkeypatch, config_file):
    config = yaml.safe_load(config_file.read_text())
    config.update(model="custom/model", pool=20)
    config_file.write_text(yaml.safe_dump(config))
    monkeypatch.setenv("CONFIG", "candidate")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-secret")
    candidate = core.settings()
    assert candidate.name == "candidate" and candidate.hybrid
    assert core.settings("baseline").model_dump() == {
        **candidate.model_dump(),
        "name": "baseline",
        "hybrid": False,
    }
    assert candidate.pool == 20
    assert candidate.model == "custom/model"
    assert "fake-secret" not in candidate.model_dump_json()


def test_yaml_settings_are_validated(config_file):
    config = yaml.safe_load(config_file.read_text())
    config["pool"] = "invalid"
    config_file.write_text(yaml.safe_dump(config))
    with pytest.raises(ValidationError, match="pool"):
        core.settings("baseline")
    config["pool"] = 1
    config_file.write_text(yaml.safe_dump(config))
    with pytest.raises(ValueError, match="retrieval pool"):
        core.settings("baseline")


def test_custom_profile_selected_from_environment(monkeypatch, config_file):
    (config_file.parent / "fast.yaml").write_text("deadline: 30\nhybrid: true\n")
    monkeypatch.setenv("CONFIG", "fast")
    fast = core.settings()
    assert fast.name == "fast" and fast.hybrid and fast.deadline == 30
    assert fast.model == core.settings("baseline").model


@pytest.mark.parametrize("profile", ["../baseline", "config", "undefined"])
def test_profile_name_must_reference_a_profile_in_configs(config_file, profile):
    with pytest.raises(ValueError, match="CONFIG"):
        core.settings(profile)
