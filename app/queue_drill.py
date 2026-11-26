"""CPU queue drill: version switch, FIFO queue and tick-window queries.

Scenario
--------
Two *published* whole configurations are picked.  The drill starts with
config A; at the beginning of tick ``switch_tick`` it switches to config B.

For every arrival batch ``(tick, source, group, frames)``:

* batches of the same tick are received in **input order** (a stable sort by
  tick gives chronological order while preserving that order inside a tick);
* a frame that the arrival-tick hardware table forwards in hardware is sent
  immediately, counted at its **forwarding tick == arrival tick**;
* everything handed to the CPU enters one FIFO queue.  When the queue has less
  free space than an incoming burst, the excess frames are tail-dropped
  ("queue full -> drop the new frames"), counted globally by arrival tick.

After **all** arrivals of a tick have been received the CPU dequeues up to
``rate`` frames.  Dequeued frames are forwarded according to the **listening
table of the dequeue tick** -- frames that were queued before a version switch
can therefore leave through the *new* table after the switch.

Scale / complexity
------------------
At most ~2e4 batches, but tick numbers and batch sizes may be 1e12.  The
simulation never iterates ticks or frames one by one:

* ticks with no arrivals are jumped over in bounded arithmetic;
* one FIFO segment (a run of identical (S,G)) is consumed with
  divmod(block size, rate), emitting constant-rate intervals;
* the stored query index is a set of piecewise-constant rate curves plus
  point prefix sums, so a port/tick window query is O(log B), never rerunning
  the drill nor scanning raw batches outside the window.

All integers are Python arbitrary precision; the stated domain
(2e4 * 1e12 == 2e16) stays inside SQLite's signed 64-bit scalar columns.
"""
from __future__ import annotations

from bisect import bisect_right
from collections import deque

from .dataplane import make_indexes, match_hardware, match_listening
from .netutils import (
    ValidationError,
    normalize_port,
    parse_ipv4,
)

# Stated scale targets.  They are used as validation bounds so computed tick
# coordinates stay well inside signed 64-bit storage.
SCALE_BATCHES = 20_000
MAX_BATCH_FRAMES = 10**12
MAX_ARRIVAL_TICK = 10**12
# Queue capacity / CPU rate are not given an explicit ceiling in the request;
# keep them generous but finite.  Total accepted frames <= 2e4 * 1e12 = 2e16.
MAX_QUEUE_PARAM = 10**18
# Forward ticks can run past MAX_ARRIVAL_TICK while a backlog drains.
MAX_QUERY_TICK = 10**18

# Request field aliases (the feature has both a form UI and a JSON API).
_REV_A_KEYS = ("revision_id_a", "rev_a", "revision_a", "from_revision_id",
               "first_revision_id", "base_revision_id", "old_revision_id",
               "config_a_id", "revision_from", "revisionIdA", "fromRevisionId",
               "firstRevisionId", "id_a", "a")
_REV_B_KEYS = ("revision_id_b", "rev_b", "revision_b", "to_revision_id",
               "second_revision_id", "target_revision_id", "new_revision_id",
               "config_b_id", "revision_to", "revisionIdB", "toRevisionId",
               "secondRevisionId", "id_b", "b")
_CFG_A_KEYS = ("config_a", "snapshot_a", "cfg_a", "first_config",
               "configA", "snapshotA", "config1", "cfg1", "first",
               "old_config", "oldConfig", "from_config", "base_config")
_CFG_B_KEYS = ("config_b", "snapshot_b", "cfg_b", "second_config",
               "configB", "snapshotB", "config2", "cfg2", "second",
               "new_config", "newConfig", "to_config", "target_config")
_LISTEN_A_KEYS = ("listening_a", "listening_a_table", "listening1",
                  "listening_old", "listeningA")
_LISTEN_B_KEYS = ("listening_b", "listening_b_table", "listening2",
                  "listening_new", "listeningB")
_RULES_A_KEYS = ("rules_a", "hardware_rules_a", "rules1", "rulesA")
_RULES_B_KEYS = ("rules_b", "hardware_rules_b", "rules2", "rulesB")
_SWITCH_KEYS = ("switch_tick", "switch_at", "change_tick", "version_switch_tick",
                "switch_t", "cutover_tick", "switchTick", "changeTick",
                "versionSwitchTick", "k")
_CAP_KEYS = ("queue_capacity", "capacity", "queue_size", "queue_limit",
             "max_queue", "queue_frames", "queueCapacity", "queueSize", "C")
_RATE_KEYS = ("cpu_rate", "rate", "frames_per_tick", "cpu_frames_per_tick",
              "process_per_tick", "cpu_budget", "dequeue_rate", "cpuRate",
              "framesPerTick", "R")
_BATCH_KEYS = ("batches", "arrivals", "items", "queue_batches", "batch_list",
               "records", "data", "points")
_FLOW_KEYS = ("traffic", "flows", "packets")


def first_present(data: dict, keys, default=None):
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return default


def parse_strict_int(value, field: str, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field} 必须是整数，不能是布尔值")
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ValueError(f"{field} 不能为空")
    try:
        n = int(str(value).strip()) if not isinstance(value, int) else value
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} 必须是整数: {value!r}") from exc
    if n < minimum:
        kind = "正整数" if minimum >= 1 else "非负整数"
        raise ValueError(f"{field} 必须是{kind}（最小 {minimum}），当前 {n}")
    if n > maximum:
        raise ValueError(f"{field} 超出允许范围（最大 {maximum}）")
    return n


def normalize_queue_request(data) -> dict:
    """Validate a create-report request.

    Returns a dict with integer params and raw revision/config references.
    Raises ValidationError with structured row issues.
    """
    issues: list[dict] = []
    if data is None:
        data = {}
    if not isinstance(data, dict):
        # Also accept a bare JSON array of batches.
        if isinstance(data, list):
            data = {"batches": data}
        else:
            raise ValidationError("请求体必须是 JSON 对象或批次数组")

    # A textarea / multipart field may carry the batch JSON as a string.
    raw_batches = first_present(data, _BATCH_KEYS)
    if raw_batches is None:
        raw_batches = first_present(data, _FLOW_KEYS)
    if isinstance(raw_batches, str):
        try:
            import json
            raw_batches = json.loads(raw_batches)
        except ValueError as exc:
            issues.append({"scope": "batches", "field": "batches",
                           "message": f"批次 JSON 解析失败: {exc}"})
            raw_batches = []
    if raw_batches is None:
        raw_batches = []

    switch_tick = capacity = rate = None
    try:
        switch_tick = parse_strict_int(
            first_present(data, _SWITCH_KEYS), "换版拍",
            minimum=1, maximum=MAX_ARRIVAL_TICK)
    except ValueError as exc:
        issues.append({"scope": "queue", "field": "switch_tick",
                       "message": str(exc)})
    try:
        capacity = parse_strict_int(
            first_present(data, _CAP_KEYS), "队列容量",
            minimum=1, maximum=MAX_QUEUE_PARAM)
    except ValueError as exc:
        issues.append({"scope": "queue", "field": "queue_capacity",
                       "message": str(exc)})
    try:
        rate = parse_strict_int(
            first_present(data, _RATE_KEYS), "CPU 每拍帧数",
            minimum=1, maximum=MAX_QUEUE_PARAM)
    except ValueError as exc:
        issues.append({"scope": "queue", "field": "cpu_rate",
                       "message": str(exc)})

    rev_a = first_present(data, _REV_A_KEYS)
    rev_b = first_present(data, _REV_B_KEYS)
    rev_a = _coerce_rev_id(rev_a, "第一份配置", issues, "revision_id_a")
    rev_b = _coerce_rev_id(rev_b, "第二份配置", issues, "revision_id_b")
    cfg_a = first_present(data, _CFG_A_KEYS)
    cfg_b = first_present(data, _CFG_B_KEYS)

    # A config reference may itself be an integer revision id.
    if rev_a is None and isinstance(cfg_a, (int, str)) and not isinstance(cfg_a, dict):
        rev_a = _coerce_rev_id(cfg_a, "第一份配置", issues, "revision_id_a")
        cfg_a = None
    if rev_b is None and isinstance(cfg_b, (int, str)) and not isinstance(cfg_b, dict):
        rev_b = _coerce_rev_id(cfg_b, "第二份配置", issues, "revision_id_b")
        cfg_b = None

    # Or the listening/rules tables may be supplied at the top level.
    if not isinstance(cfg_a, dict):
        listen_a = first_present(data, _LISTEN_A_KEYS)
        if listen_a is not None:
            cfg_a = {"listening": listen_a,
                     "rules": first_present(data, _RULES_A_KEYS, []) or []}
    if not isinstance(cfg_b, dict):
        listen_b = first_present(data, _LISTEN_B_KEYS)
        if listen_b is not None:
            cfg_b = {"listening": listen_b,
                     "rules": first_present(data, _RULES_B_KEYS, []) or []}

    batches, batch_issues = normalize_batches(raw_batches)
    issues.extend(batch_issues)

    if issues:
        err = ValidationError("CPU 队列演练输入校验失败")
        err.issues = issues
        raise err

    return {
        "revision_id_a": rev_a,
        "revision_id_b": rev_b,
        "config_a": cfg_a if isinstance(cfg_a, dict) else None,
        "config_b": cfg_b if isinstance(cfg_b, dict) else None,
        "switch_tick": switch_tick,
        "queue_capacity": capacity,
        "cpu_rate": rate,
        "batches": batches,
    }


def _coerce_rev_id(value, label: str, issues, field: str):
    if value is None or value == "":
        return None
    try:
        if isinstance(value, bool):
            raise ValueError
        return int(value)
    except (TypeError, ValueError):
        issues.append({"scope": "queue", "field": field,
                       "message": f"{label}修订号必须是整数: {value!r}"})
        return None


def normalize_batches(rows) -> tuple[list[dict], list[dict]]:
    issues: list[dict] = []
    batches: list[dict] = []
    if not isinstance(rows, list):
        raise ValidationError("批次必须是 JSON 数组")

    tick_keys = ("tick", "arrival_tick", "at_tick", "arrival", "t", "time",
                 "arrivalTick", "arrivalTime")
    src_keys = ("source", "src", "s", "ip", "source_ip", "sourceIp")
    grp_keys = ("group", "grp", "g", "group_ip", "groupIp", "group_address")
    n_keys = ("frames", "frame_count", "count", "n", "size", "num",
              "frameCount", "frame_num")

    for idx, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            issues.append({"scope": "batches", "row": idx,
                           "message": "批次必须是对象 {到达拍, 源, 组, 帧数}"})
            continue
        raw_tick = first_present(row, tick_keys)
        raw_src = first_present(row, src_keys)
        raw_grp = first_present(row, grp_keys)
        raw_n = first_present(row, n_keys)

        tick = None
        source = group = None
        frames = None
        try:
            tick = parse_strict_int(raw_tick, "到达拍", minimum=0,
                                    maximum=MAX_ARRIVAL_TICK)
        except ValueError as exc:
            issues.append({"scope": "batches", "row": idx, "field": "tick",
                           "message": str(exc)})
        try:
            source = parse_ipv4(raw_src, "源地址")
        except ValueError as exc:
            issues.append({"scope": "batches", "row": idx, "field": "source",
                           "message": str(exc)})
        try:
            # Queue mechanics only need a valid IPv4 key; do not force the
            # multicast /4 range here so arbitrary lab group ids are accepted.
            group = parse_ipv4(raw_grp, "组地址")
        except ValueError as exc:
            issues.append({"scope": "batches", "row": idx, "field": "group",
                           "message": str(exc)})
        try:
            frames = parse_strict_int(raw_n, "帧数", minimum=0,
                                      maximum=MAX_BATCH_FRAMES)
        except ValueError as exc:
            issues.append({"scope": "batches", "row": idx, "field": "frames",
                           "message": str(exc)})

        if tick is not None and source and group and frames is not None:
            batches.append({
                "order": idx - 1,
                "tick": tick, "source": source, "group": group,
                "frames": frames,
            })
    return batches, issues


# ======================================================================
# Simulation
# ======================================================================

def simulate_queue_drill(batches: list[dict], cfg_a: dict, cfg_b: dict,
                         switch_tick: int, queue_capacity: int,
                         cpu_rate: int) -> dict:
    """Run the event/bulk simulation.

    ``batches`` are in import order; this function performs a stable sort by
    tick so same-tick reception order stays equal to import order.
    """
    idx_a = make_indexes(cfg_a.get("listening", []), cfg_a.get("rules", []))
    idx_b = make_indexes(cfg_b.get("listening", []), cfg_b.get("rules", []))

    # Stable sort by tick over (original_index, batch): same-tick reception
    # order stays exactly the (import/normalized) list order.
    ordered = sorted(enumerate(batches), key=lambda ib: ib[1]["tick"])

    queue = deque()           # segments: [source, group, count]
    qsize = 0
    state_tick = 0
    state_rem = cpu_rate

    # tick -> {"arrived","accepted","dropped"}
    tick_stats: dict[int, dict] = {}
    port_blocks: dict[str, list] = {}
    service_blocks: list[tuple] = []
    outcomes: list[dict] = [None] * len(batches)

    port_cache: dict[tuple, tuple] = {}

    totals = {
        "batches": len(batches),
        "arrived_frames": 0,
        "hardware_frames": 0,
        "cpu_punted_frames": 0,
        "accepted_frames": 0,
        "overflow_frames": 0,
        "served_frames": 0,
        "hw_batches": 0,
        "cpu_batches": 0,
        "overflow_batches": 0,
    }
    peak_backlog = 0
    last_forward_tick = None

    def listen_ports(epoch: str, source: str, group: str):
        key = (epoch, source, group)
        cached = port_cache.get(key)
        if cached is not None:
            return cached
        l_idx = idx_a[0] if epoch == "a" else idx_b[0]
        entry, _match = match_listening(l_idx, source, group)
        ports = tuple(entry["ports"]) if entry else ()
        port_cache[key] = ports
        return ports

    def emit_port_point(tick: int, count: int, ports):
        if count <= 0 or not ports:
            return
        for p in ports:
            port_blocks.setdefault(str(p), []).append(
                (tick, tick, count))

    def emit_port_interval(t0: int, t1: int, per_tick: int, ports):
        if per_tick <= 0 or t1 < t0 or not ports:
            return
        for p in ports:
            port_blocks.setdefault(str(p), []).append(
                (t0, t1, per_tick))

    def emit_service_point(tick: int, count: int):
        nonlocal last_forward_tick
        if count <= 0:
            return
        service_blocks.append((tick, tick, count))
        totals["served_frames"] += count
        last_forward_tick = tick

    def emit_service_interval(t0: int, t1: int, per_tick: int):
        nonlocal last_forward_tick
        if t1 < t0 or per_tick <= 0:
            return
        service_blocks.append((t0, t1, per_tick))
        totals["served_frames"] += per_tick * (t1 - t0 + 1)
        last_forward_tick = t1

    def drain(limit_excl):
        """Dequeue across ticks until limit_excl (exclusive) or queue empty.

        Invariant on entry/return when the queue is non-empty:
        state_tick is the next tick to serve and state_rem slots remain in it.
        """
        nonlocal qsize, state_tick, state_rem
        while queue:
            t0 = state_tick
            if limit_excl is not None and t0 >= limit_excl:
                return

            epoch = "a" if t0 < switch_tick else "b"
            if epoch == "a":
                epoch_end = switch_tick  # exclusive
                if limit_excl is not None:
                    hard_end = min(epoch_end, limit_excl)
                else:
                    hard_end = epoch_end
            else:
                hard_end = limit_excl  # may be None == unbounded

            seg = queue[0]
            source, group, seg_count = seg[0], seg[1], seg[2]
            ports = listen_ports(epoch, source, group)

            # 1) Finish a partially allocated tick (segment split by rate).
            if state_rem < cpu_rate:
                take = min(seg_count, state_rem)
                emit_service_point(t0, take)
                emit_port_point(t0, take, ports)
                seg[2] -= take
                seg_count = seg[2]
                qsize -= take
                state_rem -= take
                if seg_count == 0:
                    queue.popleft()
                if state_rem == 0:
                    state_tick = t0 + 1
                    state_rem = cpu_rate
                continue

            # state_rem == cpu_rate: t0 is a fresh service tick.
            if hard_end is not None:
                cap_frames = (hard_end - t0) * cpu_rate
            else:
                cap_frames = None

            if cap_frames is not None and seg_count > cap_frames:
                # This segment fills every available tick completely.
                emit_service_interval(t0, hard_end - 1, cpu_rate)
                emit_port_interval(t0, hard_end - 1, cpu_rate, ports)
                seg[2] -= cap_frames
                qsize -= cap_frames
                state_tick = hard_end
                state_rem = cpu_rate
                continue

            # Whole segment fits inside the bounded region (or no bound).
            q_full, rem = divmod(seg_count, cpu_rate)
            if q_full:
                emit_service_interval(t0, t0 + q_full - 1, cpu_rate)
                emit_port_interval(t0, t0 + q_full - 1, cpu_rate, ports)
                moved = q_full * cpu_rate
                seg[2] -= moved
                qsize -= moved
                state_tick = t0 + q_full
                state_rem = cpu_rate
            if seg[2] > 0:
                rem_n = seg[2]
                emit_service_point(state_tick, rem_n)
                emit_port_point(state_tick, rem_n, ports)
                qsize -= rem_n
                seg[2] = 0
                state_rem = cpu_rate - rem_n
            else:
                state_rem = cpu_rate
            queue.popleft()

    i = 0
    n_batches = len(ordered)
    while i < n_batches:
        tick = ordered[i][1]["tick"]
        j = i + 1
        while j < n_batches and ordered[j][1]["tick"] == tick:
            j += 1

        stats = tick_stats.setdefault(
            tick, {"arrived": 0, "accepted": 0, "dropped": 0})

        # If the queue drained during earlier ticks, service restarts fresh
        # at this arrival tick (receive-first, then dequeue).
        if qsize == 0:
            state_tick = tick
            state_rem = cpu_rate

        epoch_idx = idx_a if tick < switch_tick else idx_b

        # Receive strictly in stable/input order within this tick.
        for k in range(i, j):
            original_index, batch = ordered[k]
            n = batch["frames"]
            row_no = (batch["order"] + 1 if isinstance(batch.get("order"), int)
                      else original_index + 1)
            stats["arrived"] += n
            totals["arrived_frames"] += n

            rule, hw_match = match_hardware(
                epoch_idx[1], batch["source"], batch["group"])
            is_hw = rule is not None and rule.get("action") == "ports"

            outcome = {
                "order": row_no,
                "tick": tick,
                "source": batch["source"],
                "group": batch["group"],
                "frames": n,
                "via": "hardware" if is_hw else "cpu",
                "hw_match": hw_match,
                "accepted": 0,
                "dropped": 0,
                "egress_ports": [],
            }

            if is_hw:
                ports = tuple(rule.get("ports") or [])
                outcome["egress_ports"] = list(ports)
                emit_port_point(tick, n, ports)
                totals["hardware_frames"] += n
                totals["hw_batches"] += 1
            else:
                if rule is not None and rule.get("action") == "cpu":
                    outcome["cpu_reason"] = "hw_action"
                else:
                    outcome["cpu_reason"] = "miss"
                totals["cpu_punted_frames"] += n
                totals["cpu_batches"] += 1

                free = queue_capacity - qsize
                accepted = n if n <= max(free, 0) else max(free, 0)
                dropped = n - accepted
                if accepted > 0:
                    if (queue and queue[-1][0] == batch["source"]
                            and queue[-1][1] == batch["group"]):
                        queue[-1][2] += accepted
                    else:
                        queue.append([batch["source"], batch["group"],
                                      accepted])
                    qsize += accepted
                if dropped > 0:
                    totals["overflow_batches"] += 1
                stats["accepted"] += accepted
                stats["dropped"] += dropped
                totals["accepted_frames"] += accepted
                totals["overflow_frames"] += dropped
                outcome["accepted"] = accepted
                outcome["dropped"] = dropped

            outcomes[original_index] = outcome

        if qsize > peak_backlog:
            peak_backlog = qsize

        next_tick = ordered[j][1]["tick"] if j < n_batches else None
        drain(next_tick)

        i = j

    # The last drain(None) happened with next_tick None already; but if there
    # were zero batches there is nothing to drain.  Ensure full drain:
    if queue:
        drain(None)

    final_backlog = qsize
    totals["final_backlog"] = final_backlog
    totals["peak_backlog"] = peak_backlog
    totals["drain_tick"] = last_forward_tick

    query_index = build_query_index(
        tick_stats=tick_stats,
        port_blocks=port_blocks,
        service_blocks=service_blocks,
        totals=totals,
        switch_tick=switch_tick,
        queue_capacity=queue_capacity,
        cpu_rate=cpu_rate,
    )

    return {
        "totals": totals,
        "outcomes": outcomes,
        "query_index": query_index,
        "tick_stats": tick_stats,
    }


# ======================================================================
# Compact query index
# ======================================================================

def build_rate_curve(blocks) -> dict:
    """Convert constant-rate intervals into a step curve + prefix integral."""
    events: dict[int, int] = {}
    for t0, t1, per_tick in blocks:
        if per_tick <= 0:
            continue
        events[t0] = events.get(t0, 0) + per_tick
        end_plus = t1 + 1
        events[end_plus] = events.get(end_plus, 0) - per_tick

    positions = sorted(events)
    rates: list[int] = []
    rate = 0
    for pos in positions:
        rate += events[pos]
        rates.append(rate)

    before = [0] * len(positions)
    for j in range(1, len(positions)):
        before[j] = (before[j - 1]
                     + rates[j - 1] * (positions[j] - positions[j - 1]))
    return {"pos": positions, "rate": rates, "before": before}


def curve_total_through(curve: dict, tick: int) -> int:
    """Total frames emitted at ticks <= tick."""
    pos = curve["pos"]
    if not pos or tick < pos[0]:
        return 0
    j = bisect_right(pos, tick) - 1
    return curve["before"][j] + curve["rate"][j] * (tick - pos[j] + 1)


def build_query_index(*, tick_stats, port_blocks, service_blocks, totals,
                      switch_tick, queue_capacity, cpu_rate) -> dict:
    ticks = sorted(tick_stats)
    arrived_prefix: list[int] = []
    accepted_prefix: list[int] = []
    dropped_prefix: list[int] = []
    a_sum = c_sum = d_sum = 0
    for t in ticks:
        s = tick_stats[t]
        a_sum += s["arrived"]
        c_sum += s["accepted"]
        d_sum += s["dropped"]
        arrived_prefix.append(a_sum)
        accepted_prefix.append(c_sum)
        dropped_prefix.append(d_sum)

    ports_curve = {
        port: build_rate_curve(blocks)
        for port, blocks in sorted(port_blocks.items())
    }
    service_curve = build_rate_curve(service_blocks)

    return {
        "ticks": ticks,
        "arrived_prefix": arrived_prefix,
        "accepted_prefix": accepted_prefix,
        "dropped_prefix": dropped_prefix,
        "ports": ports_curve,
        "service": service_curve,
        "switch_tick": switch_tick,
        "queue_capacity": queue_capacity,
        "cpu_rate": cpu_rate,
        "totals": totals,
    }


def _point_prefix_through(ticks, prefix, tick: int) -> int:
    k = bisect_right(ticks, tick)
    return prefix[k - 1] if k else 0


def query_report_index(index: dict, port: str | None = None,
                       start_tick: int = 0, end_tick: int = 0) -> dict:
    if end_tick < start_tick:
        raise ValidationError("止拍不能小于起拍")

    ticks = index["ticks"]
    dropped = (
        _point_prefix_through(ticks, index["dropped_prefix"], end_tick)
        - _point_prefix_through(ticks, index["dropped_prefix"], start_tick - 1)
    )
    arrived_window = (
        _point_prefix_through(ticks, index["arrived_prefix"], end_tick)
        - _point_prefix_through(ticks, index["arrived_prefix"], start_tick - 1)
    )
    accepted_window = (
        _point_prefix_through(ticks, index["accepted_prefix"], end_tick)
        - _point_prefix_through(ticks, index["accepted_prefix"], start_tick - 1)
    )

    accepted_through_end = _point_prefix_through(
        ticks, index["accepted_prefix"], end_tick)
    served_through_end = curve_total_through(index["service"], end_tick)
    backlog = accepted_through_end - served_through_end

    # Frames dequeued (forwarded) inside the window, any egress.
    served_window = (
        curve_total_through(index["service"], end_tick)
        - curve_total_through(index["service"], start_tick - 1)
    )

    sent = None
    curve = None
    port_key = None
    if port is not None and str(port).strip() != "":
        try:
            port_key = normalize_port(port)
        except ValueError:
            port_key = str(port).strip()
        curve = index["ports"].get(port_key)
        if curve is None:
            sent = 0
        else:
            sent = (curve_total_through(curve, end_tick)
                    - curve_total_through(curve, start_tick - 1))

    by_port_window: dict[str, int] = {}
    for p, c in index["ports"].items():
        v = (curve_total_through(c, end_tick)
             - curve_total_through(c, start_tick - 1))
        if v:
            by_port_window[p] = v

    return {
        "port": port_key,
        "start_tick": start_tick,
        "end_tick": end_tick,
        # Primary names.
        "port_sent_frames": sent,
        "overflow_dropped_frames": dropped,
        "backlog_after_end_tick": backlog,
        # Friendly aliases for varied callers.
        "sent_frames": sent,
        "sent": sent,
        "actual_sent_frames": sent,
        "egress_frames": sent,
        "port_sent": sent,
        "port_sent_count": sent,
        "sent_count": sent,
        "egress_count": sent,
        "actual_egress_frames": sent,
        "dropped_frames": dropped,
        "dropped": dropped,
        "overflow_frames": dropped,
        "global_overflow_drops": dropped,
        "overflow_drops": dropped,
        "overflow_drop_frames": dropped,
        "drop_count": dropped,
        "dropped_count": dropped,
        "tail_drops": dropped,
        "backlog": backlog,
        "queue_backlog": backlog,
        "end_backlog": backlog,
        "backlog_frames": backlog,
        "queue_length": backlog,
        "remaining_backlog": backlog,
        "backlog_at_end_tick": backlog,
        "served_frames_window": served_window,
        "dequeued_frames_window": served_window,
        "arrived_frames_window": arrived_window,
        "accepted_frames_window": accepted_window,
        "ports_in_window": by_port_window,
    }


# Friendly function aliases for callers/tests that import different names.
run_queue_drill = simulate_queue_drill
simulate_cpu_queue = simulate_queue_drill
simulate = simulate_queue_drill
query_queue_drill = query_report_index
query_index = query_report_index
