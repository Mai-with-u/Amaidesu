"""tests/agents 子域共享的 fixtures。"""

from __future__ import annotations

from typing import Iterator

import pytest

from src.modules.vision.image_store import VisionImageStore, set_image_store


@pytest.fixture
def image_store() -> Iterator[VisionImageStore]:
    """每个用例一份干净的图库：能看图的路径把图存进去换句柄。"""
    store = VisionImageStore()
    set_image_store(store)
    try:
        yield store
    finally:
        store.clear()
