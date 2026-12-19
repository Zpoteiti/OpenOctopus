"""LangGraph AsyncPostgresSaver multi-replica checkpoint tests.

Simulates stateless horizontal scaling: replica A writes checkpoints, then a
completely independent replica B (fresh engine + fresh saver pool + fresh
saver instance) restores them from PostgreSQL alone — proving zero
in-process state.
"""

from __future__ import annotations

import uuid
from typing import TypedDict

from langgraph.graph import StateGraph

from ovo_server.core.config import Settings
from ovo_server.core.db import Database


class CounterState(TypedDict):
    count: int


def _make_graph(checkpointer: object) -> object:
    async def increment(state: CounterState) -> CounterState:
        return {"count": int(state.get("count", 0)) + 1}

    builder: StateGraph[CounterState] = StateGraph(CounterState)
    builder.add_node("increment", increment)
    builder.set_entry_point("increment")
    builder.set_finish_point("increment")
    return builder.compile(checkpointer=checkpointer)


async def test_checkpoint_survives_independent_saver_instances(
    settings: Settings,
) -> None:
    thread_id = f"itest-{uuid.uuid4().hex}"

    # --- Replica A: own engine, own saver pool, writes two checkpoints. ---
    db_a = await Database.connect(settings)
    try:
        graph_a = _make_graph(db_a.saver)
        await graph_a.ainvoke(  # type: ignore[union-attr]
            {"count": 0}, config={"configurable": {"thread_id": thread_id}}
        )
        await graph_a.ainvoke(  # type: ignore[union-attr]
            {"count": 10}, config={"configurable": {"thread_id": thread_id}}
        )
    finally:
        await db_a.close()

    # --- Replica B: fully independent; restores from PostgreSQL only. ---
    db_b = await Database.connect(settings)
    try:
        stored = await db_b.saver.aget_tuple(
            {"configurable": {"thread_id": thread_id}}
        )
        assert stored is not None, "checkpoint not persisted across replicas"
        checkpoint = stored.checkpoint
        assert checkpoint is not None
        channel_values = checkpoint.get("channel_values", {})
        assert channel_values.get("count") == 11, (
            f"expected count=11 (0 -> +1 -> 10 -> +1), got {channel_values.get('count')}"
        )

        # The graph also resumes seamlessly on replica B.
        graph_b = _make_graph(db_b.saver)
        state = await graph_b.aget_state(  # type: ignore[union-attr]
            {"configurable": {"thread_id": thread_id}}
        )
        assert state is not None
        assert state.values.get("count") == 11
    finally:
        await db_b.close()


async def test_saver_setup_is_idempotent_across_replicas(settings: Settings) -> None:
    """Many replicas calling setup() concurrently/serially must not conflict."""
    for _ in range(3):
        db = await Database.connect(settings)
        try:
            assert db.saver is not None
        finally:
            await db.close()
