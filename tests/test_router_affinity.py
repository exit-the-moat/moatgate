import asyncio
from types import SimpleNamespace

import pytest

from moatgate.gateway.router import Gateway


def _make_inst(key: str, max_conc: int = 4, queue_depth: int = 8):
    return SimpleNamespace(
        key=key,
        accepting=True,
        state="ready",
        inflight=0,
        waiting=0,
        sem=asyncio.Semaphore(max_conc),
        topology=SimpleNamespace(max_concurrency=max_conc, queue_depth=queue_depth),
    )


def _make_gateway(*keys: str):
    insts = [_make_inst(k) for k in keys]
    core = SimpleNamespace(
        controller=SimpleNamespace(instances_for_model=lambda _name: insts),
    )
    return Gateway(core), insts


def test_first_two_streams_spread_sequential_and_concurrent():
    gw, _ = _make_gateway("qwen4@0,3", "qwen4@1,2")
    r1 = Gateway.context_route_info([{"role": "system", "content": "sys"}, {"role": "user", "content": "agent1"}])
    r2 = Gateway.context_route_info([{"role": "system", "content": "sys"}, {"role": "user", "content": "agent2"}])

    # Sequential placement: stream 1 completes before stream 2 starts, yet stream 2 picks the other card pair.
    i1 = gw.pick("qwen4-35b-a3b", route_info=r1)
    i2 = gw.pick("qwen4-35b-a3b", route_info=r2)
    assert i1 is not None and i2 is not None
    assert i1.key != i2.key

    # Concurrent placement on fresh gateway: inflight=1 on pair A pushes stream 2 onto pair B.
    gw2, _ = _make_gateway("qwen4@0,3", "qwen4@1,2")
    c1 = gw2.pick("qwen4-35b-a3b", route_info=r1)
    asyncio.run(gw2.acquire(c1, est_tokens=r1["est_tokens"]))
    c2 = gw2.pick("qwen4-35b-a3b", route_info=r2)
    assert c1.key != c2.key


def test_multiturn_invariance_and_strict_stickiness():
    gw, insts = _make_gateway("qwen4@0,3", "qwen4@1,2")
    sys_msg = {"role": "system", "content": "S" * 3000}
    turn1 = [sys_msg, {"role": "user", "content": "Hello task A"}]
    turn2 = [*turn1, {"role": "assistant", "content": "Working on A"}, {"role": "user", "content": "Continue A"}]
    turn3 = [*turn2, {"role": "assistant", "content": "Done step 2"}, {"role": "user", "content": "Final check"}]

    k1 = Gateway.context_route_info(turn1)["conv_key"]
    k2 = Gateway.context_route_info(turn2)["conv_key"]
    k3 = Gateway.context_route_info(turn3)["conv_key"]
    assert k1 is not None and k1 == k2 == k3

    first = gw.pick("qwen4-35b-a3b", prefix_key=k1)
    other = next(i for i in insts if i.key != first.key)
    # Even when the starting pair has active inflight=2 and the other pair is completely idle,
    # Turns 2 and 3 MUST continue where the conversation started.
    first.inflight = 2
    other.inflight = 0
    assert gw.pick("qwen4-35b-a3b", prefix_key=k2).key == first.key
    assert gw.pick("qwen4-35b-a3b", prefix_key=k3).key == first.key


def test_four_agents_shared_long_system_balance_2_plus_2():
    gw, _ = _make_gateway("qwen4@0,3", "qwen4@1,2")
    shared_sys = "X" * 2500
    picks = []
    keys = []
    for i in range(4):
        msgs = [
            {"role": "system", "content": shared_sys},
            # Differ past 512 chars so full first-user hashing distinguishes all 4 agents.
            {"role": "user", "content": ("U" * 700) + f" agent-{i}"},
        ]
        ri = Gateway.context_route_info(msgs)
        keys.append(ri["conv_key"])
        picks.append(gw.pick("qwen4-35b-a3b", route_info=ri).key)

    assert len(set(keys)) == 4
    assert picks.count("qwen4@0,3") == 2
    assert picks.count("qwen4@1,2") == 2


def test_active_token_pressure_and_failover():
    gw, insts = _make_gateway("qwen4@0,3", "qwen4@1,2")
    heavy = Gateway.context_route_info([{"role": "user", "content": "H" * 24000}])
    p1 = gw.pick("qwen4-35b-a3b", route_info=heavy)
    other = next(i for i in insts if i.key != p1.key)

    async def _run():
        await gw.acquire(p1, est_tokens=heavy["est_tokens"])
        await gw.acquire(other, est_tokens=500)
        assert gw._inflight_tokens[p1.key] == heavy["est_tokens"]
        assert gw._inflight_tokens[other.key] == 500
        # Equal inflight=1 on both replicas; new conversation picks lower token pressure (`other`).
        light = Gateway.context_route_info([{"role": "user", "content": "L" * 400}])
        p2 = gw.pick("qwen4-35b-a3b", route_info=light)
        assert p2.key == other.key
        gw.release(p1, est_tokens=heavy["est_tokens"])
        gw.release(other, est_tokens=500)
        assert gw._inflight_tokens[p1.key] == 0
        assert gw._inflight_tokens[other.key] == 0

    asyncio.run(_run())

    # Failover when sticky owner drains -> rebinds cleanly to healthy replica.
    p1.accepting = False
    rebound = gw.pick("qwen4-35b-a3b", route_info=heavy)
    assert rebound.key == other.key


def test_shared_long_system_prompt_prefix_hits_and_steering():
    gw, _ = _make_gateway("muse@0", "muse@1", "muse@2")
    long_sys_a = "A" * 1500
    long_sys_b = "B" * 1500
    long_sys_c = "C" * 1500

    # Warm each of the 3 replicas with a distinct long system prompt.
    pa = gw.pick("muse", route_info=Gateway.context_route_info([{"role": "system", "content": long_sys_a}, {"role": "user", "content": "q1"}]))
    pb = gw.pick("muse", route_info=Gateway.context_route_info([{"role": "system", "content": long_sys_b}, {"role": "user", "content": "q2"}]))
    pc = gw.pick("muse", route_info=Gateway.context_route_info([{"role": "system", "content": long_sys_c}, {"role": "user", "content": "q3"}]))
    assert len({pa.key, pb.key, pc.key}) == 3
    assert gw.prefix_hits == 0 and gw.prefix_misses == 3

    # Independent single-turn requests sharing long_sys_a/b/c steer to their warm replica and record prefix hits.
    p_a2 = gw.pick("muse", route_info=Gateway.context_route_info([{"role": "system", "content": long_sys_a}, {"role": "user", "content": "different question a"}]))
    p_b2 = gw.pick("muse", route_info=Gateway.context_route_info([{"role": "system", "content": long_sys_b}, {"role": "user", "content": "different question b"}]))
    p_c2 = gw.pick("muse", route_info=Gateway.context_route_info([{"role": "system", "content": long_sys_c}, {"role": "user", "content": "different question c"}]))
    assert p_a2.key == pa.key
    assert p_b2.key == pb.key
    assert p_c2.key == pc.key
    assert gw.prefix_hits == 3 and gw.prefix_misses == 3

    # Cleanup removes stopped replica from sys_owners as well.
    gw.cleanup_instance(pa.key)
    for sys_map in gw._sys_owners.values():
        for keys in sys_map.values():
            assert pa.key not in keys
