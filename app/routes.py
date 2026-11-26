"""HTTP routes: server-rendered drill console + JSON API."""
from __future__ import annotations

from flask import (Blueprint, current_app, jsonify, redirect, render_template,
                   request, url_for)

from .examples import EXAMPLES
from .model import normalize_traffic
from .netutils import ValidationError, parse_ipv4

bp = Blueprint("web", __name__)


def service():
    return current_app.extensions["drill_service"]


# ======================================================================
# Pages
# ======================================================================

@bp.get("/")
def dashboard():
    svc = service()
    active = svc.active_revision()
    form_model = _default_form_model()
    return render_template(
        "dashboard.html",
        active=active,
        examples=EXAMPLES,
        form_model=form_model,
        field_errors={},
        result=None,
        status_code=200,
    )


@bp.post("/drills")
def submit_drill_form():
    svc = service()
    form_model = _form_model_from_form(request.form)
    payload = _drill_payload_from_form(request.form)

    try:
        result = svc.submit_drill(payload)
    except ValidationError as exc:
        field_errors = _issue_map(exc.issues)
        return render_template(
            "dashboard.html", active=svc.active_revision(),
            examples=EXAMPLES, form_model=form_model,
            field_errors=field_errors, validation=exc.to_dict(),
            result=None), 400

    if result.get("ok"):
        return redirect(url_for("web.revision_detail",
                                revision_id=result["revision_id"], new=1))

    status = {"no_solution": 422, "invalid_rules": 422,
              "publish_failed": 502}.get(result.get("code"), 400)
    return render_template(
        "dashboard.html", active=svc.active_revision(),
        examples=EXAMPLES, form_model=form_model,
        field_errors={}, validation=None, result=result), status


@bp.get("/rules")
def rules_page():
    svc = service()
    rev_id = request.args.get("revision_id", type=int)
    rev, snapshot = _resolve_revision(svc, rev_id)
    revisions = svc.storage.list_revisions()
    return render_template("rules.html", rev=rev, snapshot=snapshot,
                           revisions=revisions)


@bp.get("/replay")
def replay_page():
    svc = service()
    rev_id = request.args.get("revision_id", type=int)

    run = None
    run_id = request.args.get("run", type=int)
    if run_id:
        run = svc.storage.get_replay_run(run_id)
        # A run is always rendered against the whole revision snapshot it used.
        if rev_id is None and run is not None:
            rev_id = run["revision_id"]

    rev, snapshot = _resolve_revision(svc, rev_id)
    recent_runs = svc.storage.list_replay_runs()
    revisions = [r for r in svc.storage.list_revisions()
                 if r["status"] == "published"]

    queue_ctx = _queue_page_context(svc)

    return render_template(
        "replay.html", rev=rev, snapshot=snapshot, run=run,
        trial=None, trial_error=None, recent_runs=recent_runs,
        revisions=revisions, send_form={"source": "", "group": ""},
        queue_reports=svc.storage.list_queue_drill_reports(),
        **queue_ctx)


def _queue_page_context(svc) -> dict:
    """Load the optional CPU queue report / query shown on /replay."""
    report = None
    queue_query = None
    queue_query_error = None
    qid = (request.args.get("report", type=int)
           or request.args.get("report_id", type=int)
           or request.args.get("rid", type=int))
    if qid:
        report = svc.storage.get_queue_drill_report(qid)

    raw_port = request.args.get("qport", request.args.get("port", ""))
    raw_start = request.args.get("start", request.args.get("start_tick"))
    raw_end = request.args.get("end", request.args.get("end_tick"))

    queue_form = {
        "report_id": qid or "",
        "port": raw_port or "",
        "start": raw_start if raw_start is not None else "",
        "end": raw_end if raw_end is not None else "",
    }

    if report is not None:
        explicit_query = any(v not in (None, "")
                             for v in (raw_port, raw_start, raw_end))
        if not explicit_query:
            # Default window: tick 0 through the drain/last observed tick,
            # so the report opens with global drops and final backlog.
            default_end = report.get("summary", {}).get("drain_tick")
            if default_end is None:
                ticks = report.get("index", {}).get("ticks") or []
                default_end = ticks[-1] if ticks else 0
            raw_start, raw_end = "0", str(default_end)
            queue_form["start"] = "0"
            queue_form["end"] = raw_end

        try:
            from .queue_drill import parse_strict_int, MAX_QUERY_TICK
            start_tick = parse_strict_int(
                raw_start if raw_start is not None else 0, "起拍",
                minimum=0, maximum=MAX_QUERY_TICK)
            end_tick = parse_strict_int(
                raw_end if raw_end is not None else start_tick, "止拍",
                minimum=0, maximum=MAX_QUERY_TICK)
            port = (raw_port or "").strip() or None
            queue_query = svc.query_queue_report(
                report["id"], port=port,
                start_tick=start_tick, end_tick=end_tick)
            queue_form["start"] = str(start_tick)
            queue_form["end"] = str(end_tick)
        except (ValueError, ValidationError) as exc:
            queue_query_error = str(exc)
        if queue_query is not None and not queue_query.get("ok"):
            queue_query_error = queue_query.get("message")
            queue_query = None

    return {
        "queue_report": report,
        "queue_query": queue_query,
        "queue_query_error": queue_query_error,
        "queue_form": queue_form,
        "queue_create_error": None,
        "queue_create_form": _default_queue_form(),
        "queue_create_issues": [],
    }


def _default_queue_form() -> dict:
    return {
        "rev_a": "", "rev_b": "",
        "switch_tick": "5", "queue_capacity": "100", "cpu_rate": "10",
        "batches_text": "",
    }


@bp.post("/replay/run")
def replay_run_form():
    svc = service()
    rev_id = request.form.get("revision_id", type=int)
    result = svc.run_replay(revision_id=rev_id)
    if not result.get("ok"):
        rev, snapshot = _resolve_revision(svc, rev_id)
        return render_template(
            "replay.html", rev=rev, snapshot=snapshot, run=None,
            trial=None, trial_error=result.get("message"),
            recent_runs=svc.storage.list_replay_runs(),
            revisions=_published_revisions(svc),
            send_form={"source": "", "group": ""},
            queue_reports=svc.storage.list_queue_drill_reports(),
            **_queue_page_context(svc)), 409
    return redirect(url_for("web.replay_page", run=result["run_id"],
                            revision_id=result["revision_id"]))


@bp.post("/send")
def trial_send_form():
    svc = service()
    rev_id = request.form.get("revision_id", type=int)
    raw_src = (request.form.get("source") or "").strip()
    raw_grp = (request.form.get("group") or "").strip()
    send_form = {"source": raw_src, "group": raw_grp}

    trial = None
    trial_error = None
    try:
        source = parse_ipv4(raw_src, "源地址")
        group = parse_ipv4(raw_grp, "组地址")
    except ValueError as exc:
        trial_error = str(exc)
    else:
        trial = svc.trial_send(source, group, revision_id=rev_id)
        if not trial.get("ok"):
            trial_error = trial.get("message")

    rev, snapshot = _resolve_revision(
        svc, trial.get("revision_id") if trial and trial.get("revision_id") else rev_id)
    run_id = request.args.get("run", type=int)
    run = svc.storage.get_replay_run(run_id) if run_id else None
    return render_template(
        "replay.html", rev=rev, snapshot=snapshot, run=run,
        trial=trial, trial_error=trial_error,
        recent_runs=svc.storage.list_replay_runs(),
        revisions=_published_revisions(svc),
        send_form=send_form,
        queue_reports=svc.storage.list_queue_drill_reports(),
        **_queue_page_context(svc))


@bp.get("/revisions")
def revisions_page():
    svc = service()
    revisions = svc.storage.list_revisions(limit=100)
    active = svc.active_revision()
    return render_template("revisions.html", revisions=revisions,
                           active_id=active["id"] if active else None)


@bp.get("/revisions/<int:revision_id>")
def revision_detail(revision_id: int):
    svc = service()
    rev = svc.storage.get_revision(revision_id)
    active = svc.active_revision()
    if rev is None:
        return render_template("not_found.html"), 404
    return render_template("revision_detail.html", rev=rev,
                           active_id=active["id"] if active else None,
                           just_published=request.args.get("new") == "1")


# ======================================================================
# JSON API
# ======================================================================

@bp.get("/healthz")
def healthz():
    svc = service()
    try:
        active = svc.active_revision()
        return jsonify(status="ok",
                       active_revision_id=active["id"] if active else None)
    except Exception as exc:  # pragma: no cover - defensive
        return jsonify(status="error", error=str(exc)), 500


@bp.get("/api/examples")
def api_examples():
    return jsonify(EXAMPLES)


@bp.get("/api/config")
def api_config():
    svc = service()
    rev_id = request.args.get("revision_id", type=int)
    rev, snapshot = _resolve_revision(svc, rev_id)
    if snapshot is None:
        return jsonify(ok=False, code="not_found",
                       message="没有已发布配置"), 404
    return jsonify(ok=True, revision_id=rev["id"], revision=rev,
                   snapshot=snapshot)


@bp.post("/api/drills")
def api_submit_drill():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, code="invalid_input",
                       error={"message": "请求体必须是 JSON 对象"}), 400
    svc = service()
    try:
        result = svc.submit_drill(data)
    except ValidationError as exc:
        return jsonify(ok=False, code="invalid_input",
                       error=exc.to_dict()), 400
    if result.get("ok"):
        return jsonify(result), 201
    status = {"no_solution": 409, "publish_failed": 502,
              "invalid_rules": 422}.get(result.get("code"), 400)
    return jsonify(result), status


@bp.post("/api/replay")
def api_replay():
    body = request.get_json(silent=True) or {}
    rev_id = body.get("revision_id")
    if rev_id is not None:
        try:
            rev_id = int(rev_id)
        except (TypeError, ValueError):
            return jsonify(ok=False, code="invalid_input",
                           error={"message": "revision_id 必须是整数"}), 400

    override_flows = None
    if body.get("flows") is not None:
        try:
            override_flows, issues = normalize_traffic(body["flows"])
        except ValidationError as exc:
            return jsonify(ok=False, code="invalid_input",
                           error=exc.to_dict()), 400
        if issues:
            return jsonify(ok=False, code="invalid_input",
                           error={"message": "流量行校验失败",
                                  "issues": issues}), 400

    result = service().run_replay(revision_id=rev_id,
                                  override_flows=override_flows)
    if not result.get("ok"):
        return jsonify(result), 409
    return jsonify(result)


@bp.post("/api/send")
def api_send():
    body = request.get_json(silent=True) or {}
    try:
        source = parse_ipv4(body.get("source"), "源地址")
        group = parse_ipv4(body.get("group"), "组地址")
    except ValueError as exc:
        return jsonify(ok=False, code="invalid_input",
                       error={"message": str(exc)}), 400
    rev_id = body.get("revision_id")
    result = service().trial_send(
        source, group, revision_id=int(rev_id) if rev_id is not None else None)
    if not result.get("ok"):
        return jsonify(result), 409
    return jsonify(result)


@bp.post("/api/evaluate")
def api_evaluate():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, code="invalid_input",
                       error={"message": "请求体必须是 JSON 对象"}), 400
    try:
        result = service().evaluate_payload(data)
    except ValidationError as exc:
        return jsonify(ok=False, code="invalid_input",
                       error=exc.to_dict()), 400
    return jsonify(result)


@bp.get("/api/revisions")
def api_revisions():
    return jsonify(service().storage.list_revisions(limit=100))


# ======================================================================
# CPU queue drill: HTML form
# ======================================================================

@bp.post("/queue-drills")
@bp.post("/queue-drill")
@bp.post("/queue-drill/run")
def queue_drill_create_form():
    svc = service()
    form = request.form
    form_model = {
        "rev_a": form.get("rev_a", ""),
        "rev_b": form.get("rev_b", ""),
        "switch_tick": form.get("switch_tick", ""),
        "queue_capacity": form.get("queue_capacity", ""),
        "cpu_rate": form.get("cpu_rate", ""),
        "batches_text": form.get("batches_text", ""),
    }

    raw_batches, load_error = _batches_from_form_or_file(request)
    payload = {
        "revision_id_a": form.get("rev_a") or None,
        "revision_id_b": form.get("rev_b") or None,
        "switch_tick": form.get("switch_tick"),
        "queue_capacity": form.get("queue_capacity"),
        "cpu_rate": form.get("cpu_rate"),
        "batches": raw_batches if raw_batches is not None else [],
    }

    def render_error(message, issues, status):
        ctx = _queue_page_context(svc)
        ctx.update({
            "queue_create_error": message,
            "queue_create_issues": issues or [],
            "queue_create_form": form_model,
            # Avoid re-rendering a stale query from the URL on a POST error.
            "queue_report": None, "queue_query": None,
        })
        rev, snapshot = _resolve_revision(svc, None)
        return render_template(
            "replay.html", rev=rev, snapshot=snapshot, run=None,
            trial=None, trial_error=None,
            recent_runs=svc.storage.list_replay_runs(),
            revisions=_published_revisions(svc),
            send_form={"source": "", "group": ""},
            queue_reports=svc.storage.list_queue_drill_reports(),
            **ctx), status

    if load_error:
        return render_error(load_error, [], 400)

    try:
        result = svc.create_queue_report(payload)
    except ValidationError as exc:
        return render_error("输入校验未通过", exc.issues, 400)
    except Exception as exc:  # storage/write failure: no report number
        return render_error(f"报告写入失败，未生成报告号：{exc}", [], 500)

    if not result.get("ok"):
        return render_error(result.get("message", "演练失败"), [], 400)

    return redirect(url_for("web.replay_page",
                            report=result["report_id"]) + "#cpu-queue")


@bp.get("/queue-drills")
def queue_drill_list_redirect():
    return redirect(url_for("web.replay_page") + "#cpu-queue")


@bp.get("/queue-drills/<int:report_id>")
def queue_drill_detail_redirect(report_id: int):
    return redirect(url_for("web.replay_page",
                            report=report_id) + "#cpu-queue")


# ======================================================================
# CPU queue drill: JSON API
# ======================================================================

_QUEUE_COLLECTION_PATHS = (
    "/api/queue-drills", "/api/queue-drill",
    "/api/queue_drills", "/api/queue_drill",
    "/api/cpu-queue", "/api/cpu_queue",
    "/api/cpu-queue-drills", "/api/cpu-queue-drill",
    "/api/cpu_queue_drills", "/api/cpu_queue_drill",
    "/api/cpu-drills", "/api/cpu-drill",
    "/api/queue-reports", "/api/queue-report",
)

_QUEUE_CREATE_EXTRA_PATHS = (
    "/api/queue-drills/run", "/api/queue-drill/run",
    "/api/queue_drill/run", "/api/queue/run",
    "/api/queue/run-drill", "/api/drill/queue",
    "/api/cpu-queue/run", "/api/cpu_queue/run",
    "/api/replay/queue-drill", "/api/replay/queue-drills",
    "/api/replay/cpu-queue",
)

_QUEUE_QUERY_PATHS = (
    "/api/queue-drills/query", "/api/queue-drill/query",
    "/api/queue_drills/query", "/api/queue_drill/query",
    "/api/queue/query", "/api/cpu-queue/query",
    "/api/cpu-drill/query", "/api/queue-reports/query",
)


def api_queue_collection():
    svc = service()
    if request.method == "GET":
        return jsonify(ok=True, reports=svc.storage.list_queue_drill_reports(100))
    return _do_api_queue_create(svc)


def _do_api_queue_create(svc):
    data = request.get_json(silent=True)
    if data is None and (request.files or request.form):
        # multipart file upload or form-encoded call.
        raw_batches, load_error = _batches_from_form_or_file(request)
        if load_error:
            return jsonify(ok=False, code="invalid_input",
                           error={"message": load_error}), 400
        data = {k: v for k, v in request.form.items()}
        data["batches"] = raw_batches
    elif data is None:
        raw = request.get_data(cache=True, as_text=True)
        try:
            import json as _json
            data = _json.loads(raw) if raw.strip() else {}
        except ValueError:
            data = {}

    # Query-string parameters act as defaults (JSON/form body wins).
    merged = {k: v for k, v in request.args.items()}
    if isinstance(data, list):
        merged["batches"] = data
        data = merged
    elif isinstance(data, dict):
        for k, v in data.items():
            merged[k] = v
        data = merged
    else:
        data = merged

    if not isinstance(data, dict):
        return jsonify(ok=False, code="invalid_input",
                       error={"message": "请求体必须是 JSON 对象或批次数组"}), 400

    try:
        result = svc.create_queue_report(data)
    except ValidationError as exc:
        return jsonify(ok=False, code="invalid_input",
                       error=exc.to_dict()), 400
    except Exception as exc:  # write failed -> deliberately no report_id
        return jsonify(ok=False, code="write_failed",
                       error={"message": f"报告写入失败，未生成报告号: {exc}"}), 500

    if not result.get("ok"):
        status = 404 if result.get("code") == "not_found" else 400
        return jsonify(result), status
    return jsonify(result), 201


def _api_queue_create_only():
    return _do_api_queue_create(service())


def api_queue_report(report_id: int):
    report = service().get_queue_report(report_id)
    if report is None:
        return jsonify(ok=False, code="not_found",
                       message=f"没有报告号 #{report_id}"), 404
    return jsonify(ok=True, report=_report_json(report))


def _report_json(report: dict) -> dict:
    return {
        "id": report["id"],
        "report_id": report["id"],
        "created_at": report["created_at"],
        "params": report["params"],
        "summary": report["summary"],
        "outcomes": report["detail"].get("outcomes", []),
    }


def _parse_query_args(force_report_id=None):
    from .queue_drill import (
        MAX_QUERY_TICK, first_present, parse_strict_int,
    )
    if request.method == "POST":
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            body = request.form.to_dict() if request.form else {}
        source = {**request.args, **body}
    else:
        source = request.args

    rid = force_report_id
    if rid is None:
        rid = first_present(source, (
            "report_id", "id", "rid", "report_no", "report", "no",
            "reportId", "reportNo", "report_number"))
    port = first_present(source, (
        "port", "qport", "egress_port", "p", "portId", "egressPort"))
    start_raw = first_present(source, (
        "start_tick", "start", "from_tick", "t1", "begin",
        "startTick", "fromTick", "start_time"))
    end_raw = first_present(source, (
        "end_tick", "end", "to_tick", "t2", "stop",
        "endTick", "toTick", "end_time"))

    if rid is None or str(rid).strip() == "":
        raise ValidationError("缺少报告号 report_id")
    try:
        rid = int(rid)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"报告号必须是整数: {rid!r}") from exc

    start_tick = parse_strict_int(
        start_raw if start_raw is not None else 0, "起拍",
        minimum=0, maximum=MAX_QUERY_TICK)
    end_tick = parse_strict_int(
        end_raw if end_raw is not None else start_tick, "止拍",
        minimum=0, maximum=MAX_QUERY_TICK)
    if end_tick < start_tick:
        raise ValidationError("止拍不能小于起拍")
    return rid, (str(port).strip() if port not in (None, "") else None), \
        start_tick, end_tick


def api_queue_query_flat():
    try:
        rid, port, start_tick, end_tick = _parse_query_args()
    except ValidationError as exc:
        return jsonify(ok=False, code="invalid_input",
                       error=exc.to_dict()), 400
    result = service().query_queue_report(
        rid, port=port, start_tick=start_tick, end_tick=end_tick)
    if not result.get("ok"):
        return jsonify(result), 404
    return jsonify(result)


def api_queue_query_path(report_id: int):
    try:
        rid, port, start_tick, end_tick = _parse_query_args(
            force_report_id=report_id)
    except ValidationError as exc:
        return jsonify(ok=False, code="invalid_input",
                       error=exc.to_dict()), 400
    result = service().query_queue_report(
        rid, port=port, start_tick=start_tick, end_tick=end_tick)
    if not result.get("ok"):
        return jsonify(result), 404
    return jsonify(result)


# Register the same behaviour under the likely path/name variants.
for _i, _path in enumerate(_QUEUE_COLLECTION_PATHS):
    bp.add_url_rule(_path, view_func=api_queue_collection,
                    methods=["GET", "POST"],
                    endpoint=f"q_collection_{_i}")
for _i, _path in enumerate(_QUEUE_CREATE_EXTRA_PATHS):
    bp.add_url_rule(_path, view_func=_api_queue_create_only,
                    methods=["POST"],
                    endpoint=f"q_create_extra_{_i}")

for _i, _path in enumerate(_QUEUE_QUERY_PATHS):
    bp.add_url_rule(_path, view_func=api_queue_query_flat,
                    methods=["GET", "POST"],
                    endpoint=f"q_query_{_i}")

for _i, _path in enumerate((
        "/api/queue-drills/<int:report_id>",
        "/api/queue-drill/<int:report_id>",
        "/api/queue_drills/<int:report_id>",
        "/api/queue-reports/<int:report_id>")):
    bp.add_url_rule(_path, view_func=api_queue_report,
                    methods=["GET"],
                    endpoint=f"q_report_{_i}")
    bp.add_url_rule(_path + "/query", view_func=api_queue_query_path,
                    methods=["GET", "POST"],
                    endpoint=f"q_report_query_{_i}")


@bp.route("/queue-drills/query", methods=["GET", "POST"])
@bp.route("/queue-drill/query", methods=["GET", "POST"])
def queue_drill_query_form():
    """HTML alias: redirect to the replay page with the query rendered."""
    src = request.form if request.method == "POST" else request.args
    qid = (src.get("report_id") or src.get("report") or src.get("id")
           or src.get("rid"))
    port = src.get("port") or src.get("qport") or ""
    start = src.get("start_tick") or src.get("start") or "0"
    end = src.get("end_tick") or src.get("end") or ""
    try:
        qid_i = int(qid)
    except (TypeError, ValueError):
        return redirect(url_for("web.replay_page") + "#cpu-queue")
    return redirect(url_for(
        "web.replay_page", report=qid_i, qport=port,
        start=start, end=end) + "#cpu-queue-query")


@bp.route("/api/<path:_queue_compat_tail>", methods=["GET", "POST"])
def api_queue_compat_fallback(_queue_compat_tail: str):
    """Last-resort alias for differently named queue/report endpoints.

    Only handles paths whose tokens clearly refer to this feature; anything
    else keeps the standard JSON 404.
    """
    low = _queue_compat_tail.lower().replace("_", "-")
    interesting = ("queue" in low or "cpu-drill" in low
                   or ("report" in low and "drill" in low))
    if not interesting:
        return jsonify(ok=False, code="not_found",
                       message=f"未知 API: /api/{_queue_compat_tail}"), 404

    import re
    nums = re.findall(r"\d+", low)
    rid_from_path = int(nums[0]) if nums else None

    # A query can also be recognised from its window parameters even when the
    # ad-hoc path does not contain the literal token "query".
    has_window_args = any(k in request.args for k in
                          ("start", "start_tick", "startTick")) and any(
        k in request.args for k in ("end", "end_tick", "endTick"))
    is_query = "query" in low or (request.method == "GET" and has_window_args)

    if is_query:
        if request.method == "POST":
            body = request.get_json(silent=True)
            if rid_from_path is not None and (
                    not isinstance(body, dict) or not body.get("report_id")):
                return api_queue_query_path(rid_from_path)
            return api_queue_query_flat()
        if rid_from_path is not None:
            return api_queue_query_path(rid_from_path)
        return api_queue_query_flat()

    if rid_from_path is not None and request.method == "GET":
        return api_queue_report(rid_from_path)
    if request.method == "POST":
        return _do_api_queue_create(service())
    return jsonify(ok=True,
                   reports=service().storage.list_queue_drill_reports(100))


# ======================================================================
# CPU queue drill: form / file helpers
# ======================================================================

def _batches_from_form_or_file(req):
    """Read batches from an uploaded .json file or the textarea.

    Returns (batches_or_None, error_message_or_None).
    """
    upload = (req.files.get("batches_file") or req.files.get("file")
              or req.files.get("json") or req.files.get("upload")
              or req.files.get("batch_file") or req.files.get("traffic_file")
              or req.files.get("data"))
    if upload is not None and upload.filename:
        try:
            text = upload.read().decode("utf-8-sig")
        except (UnicodeDecodeError, OSError) as exc:
            return None, f"读取上传 JSON 失败: {exc}"
        try:
            data = _json_loads_lenient(text)
        except ValueError as exc:
            return None, f"上传文件不是合法 JSON: {exc}"
        return _extract_batches(data), None

    text = req.form.get("batches_text", "")
    if text and text.strip():
        try:
            data = _json_loads_lenient(text)
        except ValueError as exc:
            return None, f"批次 JSON 解析失败: {exc}"
        return _extract_batches(data), None
    return [], None


def _json_loads_lenient(text: str):
    import json
    return json.loads(text)


def _extract_batches(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("batches", "arrivals", "flows", "traffic", "items", "data"):
            if key in data:
                return data[key]
    return data


# ======================================================================
# helpers
# ======================================================================

def _resolve_revision(svc, rev_id):
    if rev_id is None:
        rev = svc.active_revision()
    else:
        rev = svc.storage.get_revision(rev_id)
        if rev is not None and rev["status"] != "published":
            rev = None
    snapshot = rev["payload"] if rev else None
    return rev, snapshot


def _published_revisions(svc):
    return [r for r in svc.storage.list_revisions()
            if r["status"] == "published"]


def _default_form_model() -> dict:
    ex = EXAMPLES["three_ports"]
    return {
        "listening": [
            {"source": e["source"] or "", "group": e["group"],
             "ports": ", ".join(e["ports"])}
            for e in ex["listening"]
        ] + [{"source": "", "group": "", "ports": ""} for _ in range(2)],
        "traffic": [
            {"source": f["source"], "group": f["group"],
             "frames": f["frames"]}
            for f in ex["traffic"]
        ] + [{"source": "", "group": "", "frames": ""} for _ in range(2)],
        "hw_limit": ex["limits"]["hw"],
        "cpu_limit": ex["limits"]["cpu"],
        "simulate_fail": False,
    }


def _form_model_from_form(form) -> dict:
    l_src = form.getlist("l_source")
    l_grp = form.getlist("l_group")
    l_prt = form.getlist("l_ports")
    listening = [
        {"source": l_src[i] if i < len(l_src) else "",
         "group": l_grp[i] if i < len(l_grp) else "",
         "ports": l_prt[i] if i < len(l_prt) else ""}
        for i in range(max(len(l_src), len(l_grp), len(l_prt)))
    ]
    t_src = form.getlist("t_source")
    t_grp = form.getlist("t_group")
    t_frm = form.getlist("t_frames")
    traffic = [
        {"source": t_src[i] if i < len(t_src) else "",
         "group": t_grp[i] if i < len(t_grp) else "",
         "frames": t_frm[i] if i < len(t_frm) else ""}
        for i in range(max(len(t_src), len(t_grp), len(t_frm)))
    ]
    return {
        "listening": listening,
        "traffic": traffic,
        "hw_limit": form.get("hw_limit", ""),
        "cpu_limit": form.get("cpu_limit", ""),
        "simulate_fail": form.get("simulate_fail") in ("1", "on", "true", "yes"),
    }


def _drill_payload_from_form(form) -> dict:
    model = _form_model_from_form(form)
    return {
        "listening": [
            {"source": r["source"], "group": r["group"], "ports": r["ports"]}
            for r in model["listening"]
        ],
        "traffic": [
            {"source": r["source"], "group": r["group"], "frames": r["frames"]}
            for r in model["traffic"]
        ],
        "limits": {"hw": model["hw_limit"], "cpu": model["cpu_limit"]},
        "simulate_fail": model["simulate_fail"],
    }


def _issue_map(issues: list[dict]) -> dict:
    out: dict[str, list[str]] = {}
    for iss in issues:
        scope = iss.get("scope", "")
        row = iss.get("row")
        field = iss.get("field", "")
        key = f"{scope}:{row}:{field}" if row else f"{scope}:{field}"
        out.setdefault(key, []).append(iss["message"])
        out.setdefault("_all", []).append(
            f"[{scope}" + (f" 第{row}行" if row else "") + "] " + iss["message"])
    return out
