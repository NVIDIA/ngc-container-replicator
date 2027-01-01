#!/usr/bin/env python
# -*- coding: utf-8 -*-
import os
import stat
import subprocess
import sys
import tempfile
from unittest.mock import Mock

"""Tests for `ngc_replicator` package."""

import pytest

from ngc_replicator import ngc_replicator

try:
    from .secrets import ngcpassword, dgxpassword
    HAS_SECRETS = True
except Exception:
    HAS_SECRETS = False

secrets = pytest.mark.skipif(not HAS_SECRETS, reason="No secrets.py file found")


@pytest.fixture
def make_replicator(monkeypatch, tmpdir):
    registry = Mock()
    registry.get_state.return_value = {
        "nvidia/example": {"v1": {"docker_id": "id1"}, "v2": {"docker_id": "id2"}}
    }
    registry.docker_url.side_effect = lambda name, tag: "{}:{}".format(name, tag)
    monkeypatch.setattr(ngc_replicator, "NGCRegistry", lambda key: registry)
    monkeypatch.setattr(ngc_replicator, "DockerClient", Mock)

    def create(**config):
        replica = ngc_replicator.Replicator(
            project="nvidia", api_key="test", output_path=str(tmpdir), exporter=True, **config)
        replica.nvcr_client.url2filename.return_value = str(tmpdir.join("image.tar"))
        return replica

    return create


def test_resume_after_failed_export(make_replicator):
    replica = make_replicator()
    replica.nvcr_client.save.side_effect = [None, RuntimeError("export failed")]
    images = replica.sync_images()
    first = next(images)
    assert make_replicator().state[first.name] == {first.tag: first.docker_id}

    with pytest.raises(RuntimeError) as error:
        next(images)
    assert str(error.value) == "export failed"

    resumed = make_replicator()
    assert resumed.state[first.name] == {first.tag: first.docker_id}
    remaining = list(resumed.sync_images())
    assert len(remaining) == 1
    assert {first.tag, remaining[0].tag} == {"v1", "v2"}
    assert list(make_replicator().sync_images()) == []


def test_failed_state_write_preserves_previous_download(make_replicator, monkeypatch, tmpdir):
    replica = make_replicator()
    replica.state["nvidia/example"]["v1"] = "id1"
    replica.save_state()
    previous = tmpdir.join("state.yml").read()

    def interrupted_write(state, stream):
        stream.write("partial")
        raise OSError("disk full")

    monkeypatch.setattr(ngc_replicator.yaml, "dump", interrupted_write)
    with pytest.raises(OSError) as error:
        list(replica.sync_images())
    assert str(error.value) == "disk full"
    assert tmpdir.join("state.yml").read() == previous
    assert make_replicator().state["nvidia/example"] == {"v1": "id1"}
    assert tmpdir.listdir() == [tmpdir.join("state.yml")]


def test_dry_run_does_not_mark_images_as_downloaded(make_replicator):
    replica = make_replicator(dry_run=True)
    assert list(replica.sync_images()) == []
    replica.nvcr_client.pull.assert_not_called()
    assert len(list(make_replicator().images_to_download())) == 2


def test_empty_sync_still_creates_state_file(make_replicator):
    replica = make_replicator()
    replica.nvcr.get_state.return_value = {}
    assert list(replica.sync_images()) == []
    assert os.path.exists(replica.state_path)
    assert not make_replicator().state


def test_checkpoint_preserves_state_file_permissions(make_replicator):
    replica = make_replicator()
    replica.save_state()
    os.chmod(replica.state_path, 0o600)
    list(replica.sync_images())
    assert stat.S_IMODE(os.stat(replica.state_path).st_mode) == 0o600


@secrets
def nvsa_replicator(*, output_path):
    """
    Instance of the test NGC Registry on compute.nvidia.com (project=nvsa)
    """
    return ngc_replicator.Replicator(
        project="nvsa_clone",
        api_key=dgxpassword,
        exporter=True,
        output_path=output_path,
        min_version="16.04"
    )


@secrets
def test_clone():
    with tempfile.TemporaryDirectory() as tmpdir:
        state_file = os.path.join(tmpdir, "state.yml")
        assert not os.path.exists(state_file)
        replicator = nvsa_replicator(output_path=tmpdir)
        replicator.sync()
        assert os.path.exists(state_file)
        assert 'nvsa_clone/busybox' in replicator.state
