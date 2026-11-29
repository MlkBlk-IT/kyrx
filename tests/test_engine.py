"""End-to-end invariants of the engine and of the MCP surface."""

from __future__ import annotations

import base64

import pytest

from kyrx.config import Settings
from kyrx.engine import Engine
from kyrx.errors import LeaseNotHeldError, NotFoundError, ValidationError
from kyrx.mcp.schemas import NativeStep
from kyrx.mcp.server import build_server
from kyrx.trace.replay import compare_projections, replay_projection


def _plan(node_count: int = 3, ambiguous: int = 1) -> list[NativeStep]:
    steps = []
    for index in range(node_count):
        is_ambiguous = index < ambiguous
        steps.append(
            NativeStep(
                name=f"n{index}",
                consumes=[f"n{index - 1}"] if index else [],
                ambiguous=is_ambiguous,
                ambiguity_score=0.9 if is_ambiguous else 0.0,
                ambiguity_reason="the reducer cannot decide" if is_ambiguous else "",
            )
        )
    return steps


def _inline(text: str) -> str:
    return "inline:" + base64.b64encode(text.encode("utf-8")).decode("ascii")


async def test_a_malformed_inline_payload_is_a_validation_error(settings: Settings) -> None:
    engine = Engine(settings)

    with pytest.raises(ValidationError):
        await engine.publish("plan/x", "inline:not base64!", "summary")


async def test_a_plan_is_materialised_from_the_agent(settings: Settings) -> None:
    engine = Engine(settings)

    dag_id = await engine.intent("do the thing", 1000, _plan())

    assert dag_id in engine.plans
    assert len(engine.plans[dag_id].nodes) == 3


async def test_a_manifest_lists_the_nodes(settings: Settings) -> None:
    engine = Engine(settings)
    dag_id = await engine.intent("do the thing", 1000, _plan())

    manifest = await engine.manifest(dag_id, "main")

    assert len(manifest.node_ids) == 3
    assert manifest.handle.startswith("blake3:")


async def test_publishing_requires_a_lease(settings: Settings) -> None:
    engine = Engine(settings)
    dag_id = await engine.intent("do the thing", 1000, _plan())
    node = engine.plans[dag_id].nodes[0]

    with pytest.raises(LeaseNotHeldError):
        await engine.publish(node.id, _inline("result"), "summary")


async def test_the_full_cycle_works(settings: Settings) -> None:
    engine = Engine(settings)
    dag_id = await engine.intent("do the thing", 1000, _plan())
    node = engine.plans[dag_id].nodes[0]

    claim = await engine.claim(node.id, "agent-1")
    assert claim.lease_id is not None

    published = await engine.publish(node.id, _inline("the result"), "summary of the node")
    assert published.seq == 1

    content = await engine.read(handle=published.artifact, tier=3)
    assert content == "the result"


async def test_a_second_claim_receives_the_result_in_flight(settings: Settings) -> None:
    engine = Engine(settings)
    dag_id = await engine.intent("do the thing", 1000, _plan())
    node = engine.plans[dag_id].nodes[0]

    claim = await engine.claim(node.id, "agent-1")
    assert claim.lease_id is not None
    published = await engine.publish(node.id, _inline("the result"), "summary")

    second = await engine.claim(node.id, "agent-2")

    assert second.lease_id is None
    assert second.inflight_handle == published.artifact


async def test_a_proof_is_scoped_to_its_key(settings: Settings) -> None:
    engine = Engine(settings)
    dag_id = await engine.intent("do the thing", 1000, _plan())
    key = f"dag/{dag_id}/main/out-0"

    proof = await engine.prove(key)

    assert proof.key == key
    assert engine.cache.is_proven_absent(key) is True


async def test_the_projection_is_replayable(settings: Settings) -> None:
    engine = Engine(settings)
    dag_id = await engine.intent("do the thing", 1000, _plan())
    node = engine.plans[dag_id].nodes[0]
    await engine.claim(node.id, "agent-1")
    await engine.publish(node.id, _inline("the result"), "summary")

    live = await engine.project(dag_id, 1)
    replayed = await replay_projection(dag_id, engine.store, engine.journal, 1)

    compare_projections(live, replayed)
    assert live.payload == replayed.payload


async def test_restore_rebuilds_the_state_of_a_restart(settings: Settings) -> None:
    """A fresh engine on the same data dir finds the plans and the entries."""
    engine = Engine(settings)
    dag_id = await engine.intent("do the thing", 1000, _plan())
    node = engine.plans[dag_id].nodes[0]
    await engine.claim(node.id, "agent-1")
    published = await engine.publish(node.id, _inline("the result"), "summary")

    fresh = Engine(settings)
    await fresh.restore()

    assert dag_id in fresh.plans
    assert fresh.plans[dag_id].nodes == engine.plans[dag_id].nodes
    entries = await fresh.board.versions_prefix(f"dag/{dag_id}/")
    assert [(entry.seq, entry.artifact) for entry in entries] == [
        (published.seq, published.artifact)
    ]
    assert await fresh.read(handle=published.artifact, tier=3) == "the result"


async def test_restore_is_idempotent(settings: Settings) -> None:
    """Restoring twice on the same engine lands on the same state."""
    engine = Engine(settings)
    dag_id = await engine.intent("do the thing", 1000, _plan())
    node = engine.plans[dag_id].nodes[0]
    await engine.claim(node.id, "agent-1")
    await engine.publish(node.id, _inline("the result"), "summary")

    await engine.restore()
    keys = await engine.board.keys()
    versions = await engine.board.versions_prefix(f"dag/{dag_id}/")
    await engine.restore()

    assert await engine.board.keys() == keys
    assert await engine.board.versions_prefix(f"dag/{dag_id}/") == versions
    assert len(engine.plans) == 1


async def test_restore_reports_entries_whose_blob_went_missing(
    settings: Settings,
) -> None:
    """A lost blob is reported through the metrics, never fatal at startup."""
    engine = Engine(settings)
    dag_id = await engine.intent("do the thing", 1000, _plan())
    node = engine.plans[dag_id].nodes[0]
    await engine.claim(node.id, "agent-1")
    published = await engine.publish(node.id, _inline("the result"), "summary")
    for blob in settings.blob_dir.rglob("*"):
        if blob.is_file():
            blob.unlink()

    fresh = Engine(settings)
    await fresh.restore()  # must not raise

    assert fresh.metrics.counter("restore.orphan_artifacts") == 1
    with pytest.raises(NotFoundError):
        await fresh.read(handle=published.artifact, tier=3)


async def test_restore_skips_a_truncated_journal_line(settings: Settings) -> None:
    """A crash mid-append does not abort the startup."""
    engine = Engine(settings)
    dag_id = await engine.intent("do the thing", 1000, _plan())
    node = engine.plans[dag_id].nodes[0]
    await engine.claim(node.id, "agent-1")
    await engine.publish(node.id, _inline("the result"), "summary")
    with engine.journal.path.open("a", encoding="utf-8") as fh:
        fh.write('{"type":"entry.written","key":"dag/' + dag_id)

    fresh = Engine(settings)
    await fresh.restore()

    assert fresh.metrics.counter("restore.corrupt_lines") == 1
    entries = await fresh.board.versions_prefix(f"dag/{dag_id}/")
    assert len(entries) == 1


async def test_claim_and_project_report_their_latency(settings: Settings) -> None:
    engine = Engine(settings)
    dag_id = await engine.intent("do the thing", 1000, _plan())
    node = engine.plans[dag_id].nodes[0]
    await engine.claim(node.id, "agent-1")
    await engine.publish(node.id, _inline("the result"), "summary")

    await engine.project(dag_id, 1)

    assert len(engine.metrics.samples("claim.latency")) == 1
    assert len(engine.metrics.samples("project.latency")) == 1
    assert engine.metrics.percentile("claim.latency", 95) > 0.0


async def test_the_server_lifespan_closes_the_journal(settings: Settings) -> None:
    engine = Engine(settings)
    server = build_server(settings, engine)
    await engine.intent("do the thing", 1000, _plan())
    assert engine.journal.closed is False

    lifespan = server.settings.lifespan
    assert lifespan is not None
    async with lifespan(server):
        pass

    assert engine.journal.closed is True


async def test_the_surface_exposes_the_ten_tools(settings: Settings) -> None:
    server = build_server(settings)

    tools = await server.list_tools()

    assert {tool.name for tool in tools} == {
        "intent",
        "manifest",
        "claim",
        "beat",
        "publish",
        "read",
        "prove",
        "project",
        "fail",
        "trace",
    }
