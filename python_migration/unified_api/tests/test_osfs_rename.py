"""OsFS.rename 共享冲突有界重试机制级负例（修单 #55，QA 复验点名）。

三条铁律机械化钉死：①只重试 PermissionError（Windows 共享语义，非权限
问题）；②绝不无界重试（尝试次数恰为预算上限 _RETRY_ATTEMPTS）；③重试
穷尽仍如实上抛——真不可写不吞、写操作照常报错不静默（QA 关切点）。
"""
from __future__ import annotations

import os

import pytest

from python_migration.unified_api import osfs


def test_rename_retry_exhausted_raises_not_swallowed(tmp_path, monkeypatch):
    calls = {"n": 0}

    def always_conflict(src, dst):
        calls["n"] += 1
        raise PermissionError(13, "sharing violation")

    monkeypatch.setattr(os, "replace", always_conflict)
    fs = osfs.OsFS(str(tmp_path))
    with pytest.raises(PermissionError):
        fs.rename("a.tmp", "a")
    # 有界：尝试次数恰为预算上限，绝不无界重试；穷尽如实上抛不吞
    assert calls["n"] == osfs.OsFS._RETRY_ATTEMPTS


def test_rename_non_permission_error_not_retried(tmp_path, monkeypatch):
    calls = {"n": 0}

    def broken(src, dst):
        calls["n"] += 1
        raise FileNotFoundError(2, "no such file")

    monkeypatch.setattr(os, "replace", broken)
    fs = osfs.OsFS(str(tmp_path))
    with pytest.raises(FileNotFoundError):
        fs.rename("a.tmp", "a")
    assert calls["n"] == 1   # 只重试 PermissionError；真损坏类原样上抛，不重试不吞
