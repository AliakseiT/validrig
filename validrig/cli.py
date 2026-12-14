# SPDX-License-Identifier: Apache-2.0
"""Command-line interface: run a battery from a pack and emit artifacts."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

from validrig.diff import diff_runs
from validrig.execute import run_battery
from validrig.monitoring.ingest import MonitoringIngestError
from validrig.packio.loader import PackValidationError, load_pack
from validrig.qms.calibration_record import build_calibration_status
from validrig.qms.dossier import build_dossier
from validrig.qms.dossier_html import render_dossier_html
from validrig.qms.dossier_md import render_dossier_md
from validrig.qms.mappers import build_change_request, build_vv_plan, build_vv_report
from validrig.qms.package import build_package_manifest
from validrig.qms.render import (
    render_change_request_md,
    render_vv_report_md,
    render_yaml,
    write_text,
)
from validrig.store.runstore import RunStore
from validrig.sut.auth import MissingApiKeyError
from validrig.version import ENGINE_VERSION


def _cmd_run(args: argparse.Namespace) -> int:
    pack = load_pack(args.pack)
    store = RunStore(args.out)
    results = run_battery(pack, args.battery, store, seed=args.seed)

    print(f"validrig {ENGINE_VERSION} — pack {pack.manifest.id} v{pack.manifest.version}")
    print(f"pack_hash={pack.pack_hash[:16]} battery={args.battery} seed={args.seed}")
    for r in results:
        verdict = "PASS" if r.report["acceptance"]["overall_pass"] else "FAIL"
        print(
            f"  sut={r.sut_id} run={r.run_id} units={r.n_units} "
            f"tokens={r.usage.total_tokens} cost_chf={r.usage.cost_chf:.6f} "
            f"acceptance={verdict}"
        )
        print(f"    contract:  {store.runs_dir / r.run_id / 'contract.json'}")
        print(f"    report:    {store.runs_dir / r.run_id / 'validation_report.json'}")
    return 0


def _cmd_diff(args: argparse.Namespace) -> int:
    store = RunStore(args.out)
    diff = diff_runs(store, args.baseline, args.candidate)

    # A diff is a fact about a pair of runs, not about one run, so it lives in a
    # neutral diffs/ directory rather than inside either run's immutable record.
    diffs_dir = store.root / "diffs"
    diffs_dir.mkdir(parents=True, exist_ok=True)
    out_path = diffs_dir / f"{args.baseline}__{args.candidate}.json"
    out_path.write_text(json.dumps(diff, indent=2, sort_keys=True), encoding="utf-8")

    agg = diff["aggregate"]
    flag = "SIGNIFICANT" if agg["significant"] else "not significant"
    print(f"regression diff: {args.baseline} -> {args.candidate}")
    print(
        f"  mean score {agg['mean_score_baseline']:.4f} -> {agg['mean_score_candidate']:.4f} "
        f"(delta {agg['delta']:+.4f}, {flag})"
    )
    print(f"  item regressions={diff['n_regressions']} improvements={diff['n_improvements']}")
    changed_elems = [
        e for e in diff["element_deltas"]
        if e["status"] not in ("unchanged", "unmeasured_both")
    ]
    for e in changed_elems:
        d = "n/a" if e["delta"] is None else f"{e['delta']:+.4f}"
        print(f"    element {e['element']}: {e['status']} (iv delta {d})")
    print(f"  written: {out_path}")
    return 0


def _cmd_qms(args: argparse.Namespace) -> int:
    pack = load_pack(args.pack)
    store = RunStore(args.out)
    run = store.read_run(args.run)
    battery = pack.battery(run.pins.battery_id)
    if battery is None:
        raise KeyError(f"pack has no battery '{run.pins.battery_id}' for this run")
    grades = store.read_grades(args.run)
    validation_report = store.read_report(args.run) or {}
    contract = store.read_contract(args.run) or {}

    qms_dir = store.runs_dir / args.run / "qms"
    qms_dir.mkdir(parents=True, exist_ok=True)

    # Calibration is asynchronous: evaluate the gate as-of-now from the store.
    calibration = _calibration_summary(pack, run, store, args.out)

    plan = build_vv_plan(pack, battery)
    report = build_vv_report(
        pack, battery, run.pins, run.meta, grades, validation_report, contract,
        calibration=calibration,
    )
    write_text(qms_dir / "vv_plan.yml", render_yaml(plan))
    write_text(qms_dir / "vv_report.md", render_vv_report_md(report))
    write_text(qms_dir / "vv_report.json", json.dumps(report, indent=2, sort_keys=True))

    documents = [
        {"type": "verification_validation_plan", "path": "qms/vv_plan.yml"},
        {"type": "verification_validation_report", "path": "qms/vv_report.md"},
        {"type": "input_contract", "path": "contract.json"},
        {"type": "validation_report", "path": "validation_report.json"},
    ]
    if calibration is not None:
        status = build_calibration_status(
            run.pins, run.meta, calibration["agreement"], calibration["gate"]
        )
        write_text(qms_dir / "calibration_status.json", json.dumps(status, indent=2, sort_keys=True))
        documents.append({"type": "calibration_status", "path": "qms/calibration_status.json"})

    manifest = build_package_manifest(
        run.pins, run.meta, documents,
        report["release_recommendation"],
        calibration["gate"]["status"] if calibration else "not_collected",
    )
    write_text(qms_dir / "package_manifest.json", json.dumps(manifest, indent=2, sort_keys=True))

    s = report["summary_of_results"]
    print(f"QMS package for run {args.run} (baseline {report['attestation']['qms_baseline_tag']}):")
    print(f"  V&V plan:   {qms_dir / 'vv_plan.yml'}")
    print(
        f"  V&V report: {qms_dir / 'vv_report.md'} "
        f"[{s['passed']}/{s['total_test_cases']} passed, "
        f"recommendation={report['release_recommendation']}]"
    )
    print(f"  calibration gate: {manifest['calibration_gate_status']}")
    print(f"  manifest:   {qms_dir / 'package_manifest.json'}")
    return 0


def _calibration_summary(pack, run, store, out_root):
    """Compute agreement + gate from the calibration store, or None if no human
    grades exist yet. Kept in the CLI so the core stays free of the calib store."""
    from validrig.calibration.agreement import compute_agreement
    from validrig.calibration.gate import evaluate_gate
    from validrig.calibration.store import CalibrationStore

    calib_store = CalibrationStore(out_root)
    human = calib_store.read_human_grades(run.meta.run_id)
    if not human:
        return None
    agreement = compute_agreement(store.read_grades(run.meta.run_id), human)
    kappa_min = pack.acceptance.thresholds.get("judge_agreement_kappa_min", 0.6)
    gate = evaluate_gate(agreement, kappa_min)
    return {"agreement": agreement, "gate": gate}


def _cmd_dossier(args: argparse.Namespace) -> int:
    pack = load_pack(args.pack)
    store = RunStore(args.out)
    run = store.read_run(args.run)
    battery = pack.battery(run.pins.battery_id)
    if battery is None:
        raise KeyError(f"pack has no battery '{run.pins.battery_id}' for this run")
    calibration = _calibration_summary(pack, run, store, args.out)
    dossier = build_dossier(
        pack, battery, run, store.read_grades(args.run),
        store.read_report(args.run) or {}, store.read_contract(args.run) or {},
        calibration=calibration,
    )
    out_dir = store.runs_dir / args.run / "qms"
    out_dir.mkdir(parents=True, exist_ok=True)
    write_text(out_dir / "dossier.html", render_dossier_html(dossier))
    write_text(out_dir / "dossier.md", render_dossier_md(dossier))
    write_text(out_dir / "dossier.json", json.dumps(dossier, indent=2, sort_keys=True))
    rec = dossier["vv_report"]["release_recommendation"]
    print(f"validation dossier for run {args.run}: recommendation={rec}")
    print(f"  {out_dir / 'dossier.md'}    (renders on GitHub / in a Markdown viewer)")
    print(f"  {out_dir / 'dossier.html'}  (open in a browser; Cmd/Ctrl-P to print)")
    return 0


def _cmd_qms_change(args: argparse.Namespace) -> int:
    store = RunStore(args.out)
    diff = diff_runs(store, args.baseline, args.candidate)
    record = build_change_request(diff)

    qms_dir = store.root / "qms"
    qms_dir.mkdir(parents=True, exist_ok=True)
    stem = f"change_{args.baseline}__{args.candidate}"
    write_text(qms_dir / f"{stem}.md", render_change_request_md(record))
    write_text(qms_dir / f"{stem}.json", json.dumps(record, indent=2, sort_keys=True))

    print(f"QMS change request: {record['metadata']['change_id']}")
    print(f"  {record['impact_assessment']['safety_performance_impact']}")
    print(f"  written: {qms_dir / f'{stem}.md'}")
    return 0


def _cmd_lint(args: argparse.Namespace) -> int:
    from validrig.authoring.lint import has_errors, lint_pack

    try:
        pack = load_pack(args.pack)
    except Exception as exc:  # structural problems are lint failures too
        print(f"error: pack failed to load: {exc}", file=sys.stderr)
        return 2

    findings = lint_pack(pack)
    if not findings:
        print(f"lint: {pack.manifest.id} — no findings")
        return 0
    for f in findings:
        print(f"{f.severity}: [{f.code}] {f.message}")
    errors = sum(1 for f in findings if f.severity == "error")
    warnings = len(findings) - errors
    print(f"lint: {errors} error(s), {warnings} warning(s)")
    return 1 if has_errors(findings) else 0


def _cmd_ingest(args: argparse.Namespace) -> int:
    from validrig.ingest.pipeline import INGEST_GUARANTEE, IngestError, ingest_case
    from validrig.pathsafe import require_safe_id

    try:
        pack = load_pack(args.pack)
    except Exception as exc:
        print(f"error: pack failed to load: {exc}", file=sys.stderr)
        return 2

    raw_dir = Path(args.raw)
    raw_files = sorted(raw_dir.glob("*.json")) if raw_dir.is_dir() else []
    if not raw_files:
        print(f"error: no raw case JSON files in {raw_dir}", file=sys.stderr)
        return 1

    case_out = Path(args.pack) / "casebank" / "cases"
    store_root = (Path(args.pack) / "casebank").resolve()
    reid_out = Path(args.reid_out).resolve()
    # The re-id bundle is hospital-side only; it must never land anywhere in the
    # casebank (the engine store).
    if reid_out == store_root or store_root in reid_out.parents:
        print("error: --reid-out must be outside the pack casebank (re-id material "
              "is hospital-side only)", file=sys.stderr)
        return 2

    if args.backend == "presidio":
        from validrig.ingest.presidio_backend import PresidioPseudonymizer
        try:
            pseudo = PresidioPseudonymizer(language=args.language)
        except Exception as exc:
            print(f"error: could not init presidio ({exc}); install the [deid] extra "
                  "and the spaCy model", file=sys.stderr)
            return 2
    else:
        print(f"error: unknown backend {args.backend!r}", file=sys.stderr)
        return 2

    case_out.mkdir(parents=True, exist_ok=True)
    reid_out.mkdir(parents=True, exist_ok=True)

    n = 0
    for f in raw_files:
        doc = json.loads(f.read_text(encoding="utf-8"))
        case_id = require_safe_id(str(doc["case_id"]), "case_id")
        if doc.get("translations"):
            print(f"error: case '{case_id}' carries translations — ingest the "
                  "pre-translation source; translated text is not yet pseudonymized",
                  file=sys.stderr)
            return 2
        try:
            store, reid, report = ingest_case(
                doc.get("elements", {}), pack.case_schema, pseudo, case_id=case_id,
                also_gate=doc.get("ground_truth", {}))
        except IngestError as exc:  # post-condition failure = refuse to write
            print(f"error: {exc}", file=sys.stderr)
            return 3

        store_case = {"case_id": case_id, "elements": store,
                      "ground_truth": doc.get("ground_truth", {})}
        (case_out / f"{case_id}.json").write_text(
            json.dumps(store_case, indent=2, sort_keys=True), encoding="utf-8")
        (reid_out / f"{case_id}.reid.json").write_text(
            json.dumps(reid, indent=2, sort_keys=True), encoding="utf-8")
        print(f"  {case_id}: id_fields={report.identifier_fields} "
              f"known_ids={report.known_identifiers} ner={report.entity_types} "
              f"residual_clean={report.residual_clean}")
        n += 1

    print(f"ingested {n} case(s) -> {case_out}")
    print(f"re-id material (hospital-side) -> {reid_out}")
    print(f"guarantee: {INGEST_GUARANTEE}")
    return 0


def _cmd_new(args: argparse.Namespace) -> int:
    from validrig.authoring.scaffold import scaffold_pack

    pack_id = args.id or Path(args.dest).name
    try:
        root = scaffold_pack(args.dest, pack_id)
    except FileExistsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"scaffolded pack '{pack_id}' at {root}")
    print(f"  try: rig run {root} --battery smoke --out ./runs --seed 1")
    return 0


def _cmd_monitor(args: argparse.Namespace) -> int:
    from validrig.monitoring import build_snapshot, evaluate_drift, load_events
    from validrig.qms.pms import build_aims_event, build_pms_report
    from validrig.qms.render import render_pms_report_md

    pack = load_pack(args.pack)
    store = RunStore(args.out)
    contract = store.read_contract(args.run)
    if contract is None:
        print(f"error: no contract for run {args.run} (run a battery first)", file=sys.stderr)
        return 1

    events = load_events(args.events)
    period = args.period or (events[0].period if events else "unknown")
    snapshot = build_snapshot(events, contract, period)

    prior_snapshot = None
    if args.prior:
        prior_events = load_events(args.prior)
        prior_period = prior_events[0].period if prior_events else "prior"
        prior_snapshot = build_snapshot(prior_events, contract, prior_period)

    drift = evaluate_drift(snapshot, pack.monitoring, prior_snapshot=prior_snapshot)

    mon_dir = store.runs_dir / args.run / "monitoring" / period
    mon_dir.mkdir(parents=True, exist_ok=True)
    write_text(mon_dir / "snapshot.json", json.dumps(snapshot, indent=2, sort_keys=True))
    write_text(mon_dir / "drift.json", json.dumps(drift, indent=2, sort_keys=True))

    pms = build_pms_report(snapshot, drift)
    write_text(mon_dir / "pms_report.json", json.dumps(pms, indent=2, sort_keys=True))
    write_text(mon_dir / "pms_report.md", render_pms_report_md(pms))

    aims = build_aims_event(snapshot, drift)
    if aims is not None:
        write_text(mon_dir / "aims_event.json", json.dumps(aims, indent=2, sort_keys=True))

    print(f"monitoring snapshot for run {args.run}, period {period}:")
    print(f"  override rate: {snapshot['override_rate']['mean']:.3f} (n={snapshot['n_events']})")
    print(f"  drift status: {drift['status']}")
    for f in drift["absolute"]["findings"]:
        print(f"    absolute: {f['kind']}")
    for f in drift["trend"]["findings"]:
        print(f"    trend: {f['kind']}")
    print(f"  PMS report: {mon_dir / 'pms_report.md'}")
    if aims is not None:
        print(f"  AIMS event raised: {mon_dir / 'aims_event.json'}")
    return 0


def _cmd_publish(args: argparse.Namespace) -> int:
    from datetime import datetime, timezone

    from validrig.publish import (
        build_pipeline_content,
        emit_json,
        emit_ts,
        load_publish_spec,
    )

    pack = load_pack(args.pack)
    store = RunStore(args.runs)
    spec_path = Path(args.spec) if args.spec else Path(args.pack) / "publish.yaml"
    spec = load_publish_spec(spec_path)

    content, meta = build_pipeline_content(
        pack, store, args.run, spec, spec_path.parent,
        slug=args.slug, title=args.title, allow_pack_drift=args.allow_pack_drift,
    )
    generated_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    if args.format == "ts":
        rendered = emit_ts(content, meta, generated_at, types_module=args.types_module)
    else:
        rendered = emit_json(content)

    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered, encoding="utf-8")
        dest = str(out)
    else:
        sys.stdout.write(rendered)
        dest = "<stdout>"

    print(
        f"published {args.template} content '{content['slug']}' "
        f"({args.format}) -> {dest}",
        file=sys.stderr,
    )
    print(
        f"  pack {meta['pack_id']} v{meta['pack_version']} "
        f"pack_hash={meta['pack_hash'][:16]}",
        file=sys.stderr,
    )
    for r in meta["run_ids"]:
        marker = " (dossier run)" if r == meta["run_ids"][0] else ""
        print(f"  run {r} sut={meta['run_suts'][r]}{marker}", file=sys.stderr)
    return 0


def _cmd_ui(args: argparse.Namespace) -> int:
    try:
        import uvicorn

        from validrig.calibration.store import CalibrationStore
        from validrig.ui.app import create_app
    except ImportError:
        print(
            "The review UI needs the 'ui' extra: pip install 'validrig[ui]'",
            file=sys.stderr,
        )
        return 1

    pack = load_pack(args.pack)
    store = RunStore(args.out)
    calib_store = CalibrationStore(args.out)
    app = create_app(pack, store, calib_store, grader_id=args.grader, pack_dir=args.pack)
    print(f"Calibration review UI for pack {pack.manifest.id} at http://{args.host}:{args.port}")
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


def _cmd_runs(args: argparse.Namespace) -> int:
    if not (args.runs / "runs.sqlite").is_file():
        print("[]" if args.json else f"no runs in {args.runs}")
        return 0

    store = RunStore(args.runs)
    entries: list[tuple[str, str, dict[str, object]]] = []
    for rid in store.list_runs():
        run = store.read_run(rid)
        pins = run.pins
        if args.pack and pins.pack_id != args.pack:
            continue
        if args.battery and pins.battery_id != args.battery:
            continue
        if args.sut and pins.sut_id != args.sut:
            continue
        report = store.read_report(rid)
        overall_pass = report.get("acceptance", {}).get("overall_pass") if report else None
        acceptance = "PASS" if overall_pass is True else "FAIL" if overall_pass is False else "-"
        row: dict[str, object] = {
            "run_id": rid,
            "pack_id": pins.pack_id,
            "pack_version": pins.pack_version,
            "battery_id": pins.battery_id,
            "sut_id": pins.sut_id,
            "seed": pins.seed,
            "acceptance": acceptance,
            "timestamp": run.meta.timestamp,
        }
        entries.append((run.meta.timestamp, rid, row))

    entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
    rows = [item[2] for item in entries]
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("no runs found")
        return 0

    columns = (
        ("RUN_ID", "run_id"),
        ("PACK", "pack_id"),
        ("BATTERY", "battery_id"),
        ("SUT", "sut_id"),
        ("SEED", "seed"),
        ("ACCEPTANCE", "acceptance"),
        ("TIMESTAMP", "timestamp"),
    )
    widths = [
        max(len(header), *(len(str(r[key])) for r in rows))
        for header, key in columns
    ]
    print("  ".join(header.ljust(w) for (header, _), w in zip(columns, widths)))
    for r in rows:
        print("  ".join(str(r[key]).ljust(w) for (_, key), w in zip(columns, widths)))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rig", description="validrig — the DearAuditor Eval engine")
    parser.add_argument("--version", action="version", version=f"validrig {ENGINE_VERSION}")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run a battery from a pack")
    run.add_argument("pack", type=Path, help="path to the pack directory")
    run.add_argument("--battery", required=True, help="battery id to run")
    run.add_argument("--out", type=Path, default=Path("./runs"), help="run store root")
    run.add_argument("--seed", type=int, default=0, help="deterministic seed")
    run.set_defaults(func=_cmd_run)

    runs = sub.add_parser("runs", help="list recorded runs in a run store")
    runs.add_argument("--runs", "--out", dest="runs", type=Path, default=Path("./runs"),
                      help="run store root (default: ./runs)")
    runs.add_argument("--pack", default=None, help="filter by pack id")
    runs.add_argument("--battery", default=None, help="filter by battery id")
    runs.add_argument("--sut", default=None, help="filter by SUT id")
    runs.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    runs.set_defaults(func=_cmd_runs)

    diff = sub.add_parser("diff", help="diff two runs in a store (baseline vs candidate)")
    diff.add_argument("--runs", "--out", dest="out", type=Path, default=Path("./runs"),
                      help="run store root (default: ./runs; --out is an alias)")
    diff.add_argument("--baseline", required=True, help="baseline run id")
    diff.add_argument("--candidate", required=True, help="candidate run id")
    diff.set_defaults(func=_cmd_diff)

    qms = sub.add_parser("qms", help="emit QMS V&V plan + report for a run")
    qms.add_argument("pack", type=Path, help="path to the pack directory")
    qms.add_argument("--run", required=True, help="run id to render QMS records for")
    qms.add_argument("--runs", "--out", dest="out", type=Path, default=Path("./runs"),
                     help="run store root (default: ./runs; --out is an alias)")
    qms.set_defaults(func=_cmd_qms)

    qms_change = sub.add_parser("qms-change", help="emit a QMS change request from a run diff")
    qms_change.add_argument("--runs", "--out", dest="out", type=Path, default=Path("./runs"),
                            help="run store root (default: ./runs; --out is an alias)")
    qms_change.add_argument("--baseline", required=True, help="baseline run id")
    qms_change.add_argument("--candidate", required=True, help="candidate run id")
    qms_change.set_defaults(func=_cmd_qms_change)

    dossier = sub.add_parser("dossier", help="render a consolidated printable HTML validation dossier for a run")
    dossier.add_argument("pack", type=Path, help="path to the pack directory")
    dossier.add_argument("--run", required=True, help="run id")
    dossier.add_argument("--runs", "--out", dest="out", type=Path, default=Path("./runs"),
                         help="run store root (default: ./runs; --out is an alias)")
    dossier.set_defaults(func=_cmd_dossier)

    monitor = sub.add_parser("monitor", help="ingest production events -> monitoring snapshot + drift + PMS/AIMS")
    monitor.add_argument("pack", type=Path, help="path to the pack directory")
    monitor.add_argument("--run", required=True, help="run id whose contract to monitor against")
    monitor.add_argument("--events", required=True, type=Path, help="JSONL of pseudonymized production events")
    monitor.add_argument("--prior", type=Path, default=None, help="optional prior-period events for trend")
    monitor.add_argument("--period", default=None, help="period label (defaults to the events' period)")
    monitor.add_argument("--runs", "--out", dest="out", type=Path, default=Path("./runs"),
                         help="run store root (default: ./runs; --out is an alias)")
    monitor.set_defaults(func=_cmd_monitor)

    lint = sub.add_parser("lint", help="check a pack for authoring gaps")
    lint.add_argument("pack", type=Path, help="path to the pack directory")
    lint.set_defaults(func=_cmd_lint)

    ingest = sub.add_parser("ingest", help="pseudonymize raw cases into a pack casebank (enforced boundary)")
    ingest.add_argument("pack", help="pack directory (provides the case schema)")
    ingest.add_argument("--raw", required=True, help="directory of raw case JSON files")
    ingest.add_argument("--reid-out", required=True, dest="reid_out",
                        help="hospital-side directory for re-identification material (must be outside the casebank)")
    ingest.add_argument("--backend", default="presidio", help="pseudonymizer backend")
    ingest.add_argument("--language", default="en", help="analysis language (e.g. en, de)")
    ingest.set_defaults(func=_cmd_ingest)

    new = sub.add_parser("new", help="scaffold a new runnable pack skeleton")
    new.add_argument("dest", type=Path, help="destination directory for the new pack")
    new.add_argument("--id", default=None, help="pack id (defaults to the directory name)")
    new.set_defaults(func=_cmd_new)

    publish = sub.add_parser(
        "publish",
        help="emit site-ready content from pinned runs (authored prose from the "
             "pack's publish.yaml + machine facts from run artifacts)",
    )
    publish.add_argument("pack", type=Path, help="path to the pack directory")
    publish.add_argument("--runs", type=Path, default=Path("./runs"),
                         help="run store root holding the pinned runs")
    publish.add_argument("--run", action="append", required=True, metavar="RUN_ID",
                         help="pinned run id to publish from (repeatable; the first "
                              "one supplies the embedded dossier)")
    publish.add_argument("--template", choices=["pipeline"], default="pipeline",
                         help="content shape to emit (only 'pipeline' for now)")
    publish.add_argument("--format", choices=["ts", "json"], default="ts",
                         help="output format: TypeScript module or JSON object")
    publish.add_argument("--out", type=Path, default=None,
                         help="output file (default: stdout)")
    publish.add_argument("--spec", type=Path, default=None,
                         help="publish spec path (default: <pack>/publish.yaml)")
    publish.add_argument("--slug", default=None, help="override the spec's slug")
    publish.add_argument("--title", default=None, help="override the spec's title")
    publish.add_argument("--types-module", default="./types", dest="types_module",
                         help="module the TS type is imported from (default ./types)")
    publish.add_argument("--allow-pack-drift", action="store_true",
                         help="publish even when the pack directory no longer hashes "
                              "to the runs' pinned pack_hash")
    publish.set_defaults(func=_cmd_publish)

    ui = sub.add_parser("ui", help="launch the calibration review UI (needs the 'ui' extra)")
    ui.add_argument("pack", type=Path, help="path to the pack directory")
    ui.add_argument("--runs", "--out", dest="out", type=Path, default=Path("./runs"),
                    help="run store root (default: ./runs; --out is an alias)")
    ui.add_argument("--grader", default="reviewer", help="grader identity for recorded grades")
    ui.add_argument("--host", default="127.0.0.1", help="bind host (default localhost only)")
    ui.add_argument("--port", type=int, default=8080, help="bind port")
    ui.set_defaults(func=_cmd_ui)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    try:
        return args.func(args)
    except (
        FileNotFoundError,
        KeyError,
        ValueError,
        OSError,
        yaml.YAMLError,
        PackValidationError,
        MonitoringIngestError,
        MissingApiKeyError,
    ) as exc:
        msg = exc.args[0] if isinstance(exc, KeyError) and len(exc.args) == 1 else exc
        print(f"error: {msg}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
