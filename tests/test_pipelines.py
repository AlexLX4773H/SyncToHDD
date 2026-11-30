import asyncio
import tempfile
import time
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from synctohdd.api.app import app
from synctohdd.config import AppConfig, PipelineConfig, SyncPairConfig, load_config, save_config
from synctohdd.engine.manager import sync_manager


@pytest.fixture
def isolated_config(tmp_path, monkeypatch):
    """Point config load/save at a throwaway file so tests never touch the real config.yaml."""
    cfg_path = tmp_path / "config.yaml"
    monkeypatch.setenv("SYNCTOHDD_CONFIG", str(cfg_path))
    save_config(AppConfig())
    yield cfg_path


@pytest.fixture
def clean_engine():
    """Start and finish each test with an idle engine and empty queue."""
    sync_manager.cancel_current_sync(clear_queue=True)
    sync_manager.clear_queue()
    yield sync_manager
    t0 = time.time()
    while sync_manager.active_run_id and time.time() - t0 < 10:  # a real run (not a simulated busy flag)
        time.sleep(0.05)
    sync_manager.is_running = False
    sync_manager.clear_queue()


def make_pair(pair_id, source="/tmp/src", destination="/tmp/dst"):
    return SyncPairConfig(id=pair_id, name=pair_id.upper(), source=source, destination=destination)


def wait_until_idle(timeout=15.0):
    t0 = time.time()
    while sync_manager.is_busy and time.time() - t0 < timeout:
        time.sleep(0.05)
    assert not sync_manager.is_busy, "engine did not go idle in time"


# --- Config -----------------------------------------------------------------

def test_config_without_pipelines_key_loads_and_saves_cleanly(isolated_config):
    isolated_config.write_text(
        yaml.safe_dump({"sync_pairs": [{"id": "a", "name": "A", "source": "/s", "destination": "/d"}]}),
        encoding="utf-8",
    )
    cfg = load_config()
    assert cfg.pipelines == []

    save_config(cfg)
    assert "pipelines" not in yaml.safe_load(isolated_config.read_text(encoding="utf-8"))

    cfg.pipelines.append(PipelineConfig(name="Nightly Backup", steps=["a"], stop_on_failure=True))
    save_config(cfg)
    reloaded = load_config()
    assert len(reloaded.pipelines) == 1
    assert reloaded.pipelines[0].id == "nightly-backup"
    assert reloaded.pipelines[0].steps == ["a"]
    assert reloaded.pipelines[0].stop_on_failure is True


def test_pipeline_ensure_id_avoids_collisions():
    existing = [PipelineConfig(id="nightly-backup", name="Nightly Backup")]
    new = PipelineConfig(name="Nightly Backup")
    assert new.ensure_id(existing) == "nightly-backup-2"
    assert PipelineConfig(id="keep-me", name="X").ensure_id(existing) == "keep-me"


def test_pipeline_validation_messages():
    cfg = AppConfig(sync_pairs=[make_pair("a")])
    assert cfg.pipeline_error(PipelineConfig(name="  ", steps=["a"])) == "Pipeline name is required"
    assert cfg.pipeline_error(PipelineConfig(name="P", steps=["", " "])) == "A pipeline needs at least one step"
    assert "ghost" in cfg.pipeline_error(PipelineConfig(name="P", steps=["a", "ghost"]))
    ok = PipelineConfig(name=" P ", steps=[" a "])
    assert cfg.pipeline_error(ok) is None
    assert ok.name == "P" and ok.steps == ["a"]


# --- Engine -----------------------------------------------------------------

def test_enqueue_pipeline_when_busy_keeps_order_and_does_not_dedupe(clean_engine):
    cfg = AppConfig(sync_pairs=[make_pair("p1"), make_pair("p2"), make_pair("p3")])
    pipeline = PipelineConfig(id="pl", name="PL", steps=["p1", "p2", "p3", "ghost"], stop_on_failure=True)

    sync_manager.is_running = True  # simulate an active sync
    sync_manager.enqueue_job(cfg.get_pair_by_id("p2"), dry_run=False)  # p2 already queued on its own

    result = asyncio.run(sync_manager.enqueue_pipeline(pipeline, dry_run=False, config=cfg))
    assert result["status"] == "queued"
    assert result["queue_position"] == 2
    assert result["steps_queued"] == 3
    assert result["skipped_steps"] == ["ghost"]

    queue = sync_manager.get_queue()
    assert [j["pair_id"] for j in queue] == ["p2", "p1", "p2", "p3"]
    assert queue[0]["pipeline_name"] is None
    steps = queue[1:]
    assert [j["step_index"] for j in steps] == [1, 2, 3]
    assert {j["step_total"] for j in steps} == {3}
    assert {j["pipeline_run_id"] for j in steps} == {result["pipeline_run_id"]}
    assert {j["pipeline_name"] for j in steps} == {"PL"}


def test_enqueue_pipeline_with_no_runnable_steps_raises(clean_engine):
    cfg = AppConfig(sync_pairs=[make_pair("p1")])
    pipeline = PipelineConfig(id="pl", name="PL", steps=["ghost-1", "ghost-2"])
    with pytest.raises(ValueError, match="no runnable steps"):
        asyncio.run(sync_manager.enqueue_pipeline(pipeline, config=cfg))
    assert sync_manager.get_queue() == []


def test_abort_pipeline_run_only_removes_that_run(clean_engine):
    cfg = AppConfig(sync_pairs=[make_pair("p1"), make_pair("p2")])
    sync_manager.is_running = True
    run_a = asyncio.run(sync_manager.enqueue_pipeline(PipelineConfig(id="a", name="A", steps=["p1", "p2"]), config=cfg))
    sync_manager.enqueue_job(cfg.get_pair_by_id("p1"), dry_run=True)
    run_b = asyncio.run(sync_manager.enqueue_pipeline(PipelineConfig(id="b", name="B", steps=["p2"]), config=cfg))

    removed = sync_manager._abort_pipeline_run(run_a["pipeline_run_id"])
    assert removed == 2
    remaining = sync_manager.get_queue()
    assert [(j["pair_id"], j["pipeline_run_id"]) for j in remaining] == [
        ("p1", None),
        ("p2", run_b["pipeline_run_id"]),
    ]


@pytest.mark.parametrize("stop_on_failure, expected_remaining", [(True, 0), (False, 2)])
def test_failed_step_respects_stop_on_failure(clean_engine, stop_on_failure, expected_remaining):
    cfg = AppConfig(sync_pairs=[make_pair("p1"), make_pair("p2"), make_pair("p3")])
    pipeline = PipelineConfig(id="pl", name="PL", steps=["p1", "p2", "p3"], stop_on_failure=stop_on_failure)
    sync_manager.is_running = True
    asyncio.run(sync_manager.enqueue_pipeline(pipeline, config=cfg))

    first_step = sync_manager._queue.pop(0)  # what _process_next_in_queue would start
    note = sync_manager._finish_pipeline_step(first_step, "failed")

    assert len(sync_manager.get_queue()) == expected_remaining
    if stop_on_failure:
        assert "stopped" in note
    else:
        assert note is None  # steps 2 and 3 still pending, nothing to announce


# --- REST API ---------------------------------------------------------------

def test_pipeline_api_crud(isolated_config, clean_engine):
    with TestClient(app) as client:
        for pid in ("crud-p1", "crud-p2"):
            assert client.post("/api/pairs", json={"id": pid, "name": pid, "source": "/s", "destination": "/d"}).status_code == 201

        created = client.post("/api/pipelines", json={"name": "Nightly", "steps": ["crud-p1", "crud-p2"]})
        assert created.status_code == 201
        assert created.json()["id"] == "nightly"
        assert created.json()["stop_on_failure"] is False

        assert [p["id"] for p in client.get("/api/pipelines").json()] == ["nightly"]
        assert client.get("/api/pipelines/nightly").json()["steps"] == ["crud-p1", "crud-p2"]

        updated = client.put(
            "/api/pipelines/nightly",
            json={"name": "Nightly Renamed", "steps": ["crud-p2", "crud-p1"], "stop_on_failure": True},
        )
        assert updated.status_code == 200
        body = client.get("/api/pipelines/nightly").json()
        assert body["id"] == "nightly"
        assert body["name"] == "Nightly Renamed"
        assert body["steps"] == ["crud-p2", "crud-p1"]
        assert body["stop_on_failure"] is True

        bad_step = client.post("/api/pipelines", json={"name": "Bad", "steps": ["crud-p1", "nope"]})
        assert bad_step.status_code == 400
        assert "nope" in bad_step.json()["detail"]
        assert client.post("/api/pipelines", json={"name": "Empty", "steps": []}).status_code == 400
        assert client.put("/api/pipelines/missing", json={"name": "X", "steps": ["crud-p1"]}).status_code == 404

        assert client.delete("/api/pipelines/nightly").status_code == 200
        assert client.get("/api/pipelines/nightly").status_code == 404
        assert client.delete("/api/pipelines/nightly").status_code == 404


def test_deleting_pair_strips_it_from_pipelines(isolated_config):
    with TestClient(app) as client:
        for pid in ("strip-p1", "strip-p2"):
            client.post("/api/pairs", json={"id": pid, "name": pid, "source": "/s", "destination": "/d"})
        client.post("/api/pipelines", json={"id": "strip", "name": "Strip", "steps": ["strip-p1", "strip-p2", "strip-p1"]})

        assert client.delete("/api/pairs/strip-p1").status_code == 200
        assert client.get("/api/pipelines/strip").json()["steps"] == ["strip-p2"]


def test_run_pipeline_executes_steps_in_order(isolated_config, clean_engine):
    with TestClient(app) as client, \
         tempfile.TemporaryDirectory() as src1, tempfile.TemporaryDirectory() as dst1, \
         tempfile.TemporaryDirectory() as src2, tempfile.TemporaryDirectory() as dst2:
        (Path(src1) / "one.txt").write_text("one", encoding="utf-8")
        (Path(src2) / "two.txt").write_text("two", encoding="utf-8")
        client.post("/api/pairs", json={"id": "run-p1", "name": "Run P1", "source": src1, "destination": dst1})
        client.post("/api/pairs", json={"id": "run-p2", "name": "Run P2", "source": src2, "destination": dst2})
        client.post("/api/pipelines", json={"id": "run-pl", "name": "Run PL", "steps": ["run-p2", "run-p1"]})

        try:
            res = client.post("/api/pipelines/run-pl/run", json={"dry_run": False})
            assert res.status_code == 200
            assert res.json()["status"] == "started"
            assert res.json()["steps_queued"] == 2

            wait_until_idle()
            assert (Path(dst1) / "one.txt").exists()
            assert (Path(dst2) / "two.txt").exists()

            runs = []
            for pid in ("run-p1", "run-p2"):
                runs += client.get(f"/api/runs?pair_id={pid}").json()["runs"]
            assert {r["status"] for r in runs} == {"completed"}
            started_order = [r["sync_pair_id"] for r in sorted(runs, key=lambda r: r["started_at"])]
            assert started_order == ["run-p2", "run-p1"]

            # While the engine is busy, a pipeline run is queued instead of started
            sync_manager.is_running = True
            queued = client.post("/api/pipelines/run-pl/run", json={"dry_run": True})
            assert queued.json()["status"] == "queued"
            assert queued.json()["queue_position"] == 1
            assert all(j["dry_run"] for j in client.get("/api/sync/queue").json()["queue"])

            assert client.post("/api/pipelines/does-not-exist/run", json={}).status_code == 404
        finally:
            sync_manager.is_running = False
            sync_manager.clear_queue()
            for pid in ("run-p1", "run-p2"):
                client.delete(f"/api/runs?pair_id={pid}&keep_running=false")


@pytest.mark.parametrize("stop_on_failure", [True, False])
def test_run_pipeline_failure_handling_end_to_end(isolated_config, clean_engine, stop_on_failure):
    with TestClient(app) as client, \
         tempfile.TemporaryDirectory() as src, tempfile.TemporaryDirectory() as dst, \
         tempfile.TemporaryDirectory() as bad_dst:
        (Path(src) / "good.txt").write_text("good", encoding="utf-8")
        missing_src = str(Path(src) / "does-not-exist")
        client.post("/api/pairs", json={"id": "fail-bad", "name": "Bad", "source": missing_src, "destination": bad_dst})
        client.post("/api/pairs", json={"id": "fail-good", "name": "Good", "source": src, "destination": dst})
        client.post(
            "/api/pipelines",
            json={"id": "fail-pl", "name": "Fail PL", "steps": ["fail-bad", "fail-good"], "stop_on_failure": stop_on_failure},
        )

        try:
            assert client.post("/api/pipelines/fail-pl/run", json={}).json()["status"] == "started"
            wait_until_idle()

            bad_runs = client.get("/api/runs?pair_id=fail-bad").json()["runs"]
            good_runs = client.get("/api/runs?pair_id=fail-good").json()["runs"]
            assert [r["status"] for r in bad_runs] == ["failed"]
            if stop_on_failure:
                assert good_runs == []
                assert not (Path(dst) / "good.txt").exists()
            else:
                assert [r["status"] for r in good_runs] == ["completed"]
                assert (Path(dst) / "good.txt").exists()
        finally:
            for pid in ("fail-bad", "fail-good"):
                client.delete(f"/api/runs?pair_id={pid}&keep_running=false")


# --- Web UI -----------------------------------------------------------------

def test_queued_pipeline_steps_are_tagged_in_queue_views(isolated_config, clean_engine):
    with TestClient(app) as client:
        for pid in ("tag-p1", "tag-p2"):
            client.post("/api/pairs", json={"id": pid, "name": f"Tag {pid}", "source": "/s", "destination": "/d"})
        client.post("/api/pipelines", json={"id": "tag-pl", "name": "Tagged PL", "steps": ["tag-p1", "tag-p2"]})

        sync_manager.is_running = True  # hold the steps in the queue
        assert client.post("/api/pipelines/tag-pl/run", json={}).json()["status"] == "queued"

        for path in ("/active", "/", "/runs"):
            html = client.get(path).text
            assert "badge-pipeline" in html, path
            assert "Tagged PL" in html, path
        assert "Tagged PL &middot; 2/2" in client.get("/active").text

def test_pipeline_web_pages_and_form_save(isolated_config):
    with TestClient(app) as client:
        for pid in ("web-p1", "web-p2"):
            client.post("/api/pairs", json={"id": pid, "name": f"Web {pid}", "source": "/s", "destination": "/d"})

        listing = client.get("/pipelines")
        assert listing.status_code == 200
        assert "Pipeline Jobs" in listing.text
        assert "No pipelines yet" in listing.text
        assert 'href="/pipelines"' in client.get("/").text  # sidebar nav entry

        new_form = client.get("/pipelines/new")
        assert new_form.status_code == 200
        assert "Web web-p1" in new_form.text

        saved = client.post(
            "/pipelines/save",
            data={"name": "Web Pipeline", "steps": ["web-p2", "web-p1"], "stop_on_failure": "true"},
            follow_redirects=False,
        )
        assert saved.status_code == 303
        pipeline = load_config().get_pipeline_by_id("web-pipeline")
        assert pipeline.steps == ["web-p2", "web-p1"]
        assert pipeline.stop_on_failure is True

        listing = client.get("/pipelines")
        assert "Web Pipeline" in listing.text
        assert "Stop pipeline" in listing.text

        edit_form = client.get("/pipelines/web-pipeline/edit")
        assert edit_form.status_code == 200
        assert '["web-p2", "web-p1"]' in edit_form.text

        # Editing keeps the ID and replaces steps; unchecked checkbox turns stop_on_failure off
        client.post("/pipelines/save", data={"id": "web-pipeline", "name": "Web Pipeline", "steps": ["web-p1"]}, follow_redirects=False)
        pipeline = load_config().get_pipeline_by_id("web-pipeline")
        assert pipeline.steps == ["web-p1"]
        assert pipeline.stop_on_failure is False

        invalid = client.post("/pipelines/save", data={"name": "No Steps"}, follow_redirects=False)
        assert invalid.status_code == 400
        assert "A pipeline needs at least one step" in invalid.text

        assert client.get("/pipelines/missing/edit").status_code == 404
