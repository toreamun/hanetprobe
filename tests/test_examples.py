"""The example configuration files load without errors."""

from pathlib import Path

import pytest

from hanetprobe import probe_app

EXAMPLES = sorted(
    p
    for p in (Path(__file__).parent.parent / "examples").glob("*.yaml")
    if p.name != "docker-compose.yaml"
)


def test_examples_exist() -> None:
    assert EXAMPLES


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda p: p.name)
def test_example_loads(example: Path) -> None:
    config = probe_app.load_configuration(str(example))
    assert config.mqtt.host
