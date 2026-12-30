# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
#
# SPDX-License-Identifier: MIT

import pytest

from fake_configfs import FakeConfigfs


@pytest.fixture
def configfs(tmp_path, monkeypatch):
    """USB gadgets in ordinary directories."""
    fake = FakeConfigfs(tmp_path / "sys")
    fake.install(monkeypatch)
    return fake
