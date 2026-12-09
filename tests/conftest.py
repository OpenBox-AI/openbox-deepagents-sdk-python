from __future__ import annotations

import pytest

from openbox_deepagent import create_openbox_middleware
from tests.fake_core import FakeCore


@pytest.fixture
def fake_core():
    core = FakeCore()
    yield core
    core.close()


@pytest.fixture
def make_middleware(fake_core):
    """Real middleware (real client, real base-SDK hook runtime) against ``fake_core``."""
    built = []

    def make(**options):
        mw = create_openbox_middleware(
            api_url=fake_core.url,
            api_key="obx_test_fakecore",
            agent_name="DeepTest",
            validate=False,
            **options,
        )
        mw._config.hitl.poll_interval_ms = 10
        built.append(mw)
        return mw

    yield make
    for mw in built:
        mw._core_runtime.close()  # uninstall the process-wide instrumentation
