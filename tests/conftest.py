import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))

from tests.lab import Lab, has_docker

IMAGES = os.environ.get("SLOWTRIAL_IMAGES", "mysql:8.4.13 mariadb:11.8.10").split()


def need_docker() -> None:
    if not has_docker():
        if os.environ.get("CI") and sys.platform == "linux":
            pytest.fail("the tests with a server need Docker, which CI on Linux has")
        pytest.skip("needs Docker with Linux containers")


@pytest.fixture(scope="session", params=IMAGES)
def lab(request: pytest.FixtureRequest) -> Iterator[Lab]:
    need_docker()
    with Lab(str(request.param)) as started:
        started.load()
        yield started


@pytest.fixture
def shop(lab: Lab) -> Lab:
    lab.reset()
    return lab
