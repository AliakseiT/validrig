# SPDX-License-Identifier: Apache-2.0
"""FastAPI app for judge calibration review.

The app factory takes the pack, the run store, and a calibration store, plus the
active grader identity. It renders sampled generations for double-grading and
computes judge-human agreement. It is deliberately small and stateless beyond the
two stores.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from validrig.authoring.adjudicate import adjudicated_case_ids, adjudication_path, write_adjudication
from validrig.calibration.agreement import compute_agreement
from validrig.calibration.gate import evaluate_gate
from validrig.calibration.models import HumanGrade
from validrig.calibration.sample import select_calibration_sample
from validrig.calibration.store import CalibrationStore
from validrig.models.pack import Adjudication, Pack
from validrig.pathsafe import confined_path, is_safe_id
from validrig.perturb.expand import expand_battery
from validrig.store.runstore import RunStore

_TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

DEFAULT_KAPPA_MIN = 0.6


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _key_str(key: tuple[str, str, int]) -> str:
    return f"{key[0]}::{key[1]}::{key[2]}"


def _parse_key(s: str) -> tuple[str, str, int]:
    case_id, perturbation_id, sample_idx = s.split("::")
    return (case_id, perturbation_id, int(sample_idx))


def _guard_id(value: str, kind: str) -> str:
    """Reject unsafe path-parameter ids with a 400 before any filesystem use."""
    if not is_safe_id(value):
        raise HTTPException(status_code=400, detail=f"invalid {kind}")
    return value


def create_app(
    pack: Pack,
    store: RunStore,
    calib_store: CalibrationStore,
    grader_id: str = "reviewer",
    now: Callable[[], str] | None = None,
    pack_dir: str | Path | None = None,
) -> FastAPI:
    app = FastAPI(title="validrig — Review")
    clock = now or _utc_now
    kappa_min = pack.acceptance.thresholds.get("judge_agreement_kappa_min", DEFAULT_KAPPA_MIN)
    fraction = pack.judge.calibration_fraction

    def _documents_for(run_id: str) -> dict[tuple, str]:
        run = store.read_run(run_id)
        battery = pack.battery(run.pins.battery_id)
        if battery is None:
            return {}
        return {
            (u.case_id, u.perturbation_id, u.sample_idx): u.document
            for u in expand_battery(pack, battery)
        }

    def _reference_output_for(run_id: str, case_id: str) -> str | None:
        """Load an optional local reference output for the calibration view.

        This is intentionally read-only and confined to ``pack_dir``. The
        reference is not loaded for the blind gold-authoring view, and its path
        is never copied into the run store or returned by an API endpoint.
        """

        if pack_dir is None:
            return None
        case = pack.case(case_id)
        if case is None:
            return None
        run = store.read_run(run_id)
        sut = pack.sut(run.pins.sut_id)
        configured_key = (
            str(sut.binding.params.get("reference_key"))
            if sut is not None and sut.binding.params.get("reference_key")
            else None
        )
        keys = [configured_key] if configured_key else []
        keys.extend(k for k in ("reference_output", "baseline_output", "baseline", "output") if k not in keys)
        reference = next((case.references.get(k) for k in keys if case.references.get(k)), None)
        if not reference or reference.startswith(("http://", "https://", "file://")):
            return None
        try:
            path = confined_path(pack_dir, reference)
            if not path.is_file() or path.stat().st_size > 10 * 1024 * 1024:
                return None
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError, ValueError):
            return None
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            return text
        if isinstance(value, dict) and "raw_output" in value:
            value = value["raw_output"]
        elif isinstance(value, dict) and "output" in value:
            value = value["output"]
        return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)

    def _sample_for(run_id: str) -> list[tuple]:
        run = store.read_run(run_id)
        gens = store.read_generations(run_id)
        keys = [(g.case_id, g.perturbation_id, g.sample_idx) for g in gens]
        return select_calibration_sample(keys, fraction, seed=run.pins.seed)

    def _next_pending(items: list, done: set, current) -> Any:
        if current in items:
            idx = items.index(current)
            ordered = items[idx + 1 :] + items[:idx]
        else:
            ordered = items
        return next((item for item in ordered if item != current and item not in done), None)

    def _next_ungraded_key(run_id: str, after_key: tuple[str, str, int]) -> str | None:
        nxt = _next_pending(_sample_for(run_id), calib_store.graded_keys(run_id), after_key)
        return _key_str(nxt) if nxt is not None else None

    def _next_unadjudicated_case(after_case_id: str) -> str | None:
        case_ids = [c.case_id for c in sorted(pack.cases, key=lambda c: c.case_id)]
        done = adjudicated_case_ids(pack_dir) if pack_dir else set()
        return _next_pending(case_ids, done, after_case_id)

    def _load_adjudication(case_id: str) -> Adjudication | None:
        if pack_dir is not None:
            path = adjudication_path(pack_dir, case_id)
            if path.is_file():
                return Adjudication(**json.loads(path.read_text(encoding="utf-8")))
        return pack.adjudication(case_id)

    def _run_summary(run_id: str) -> dict[str, Any]:
        sample = _sample_for(run_id)
        graded = calib_store.graded_keys(run_id)
        agreement = compute_agreement(
            store.read_grades(run_id), calib_store.read_human_grades(run_id)
        )
        gate = evaluate_gate(agreement, kappa_min)
        run = store.read_run(run_id)
        return {
            "run_id": run_id,
            "sut_id": run.pins.sut_id,
            "sample_size": len(sample),
            "graded_count": len(graded & set(sample)),
            "gate": gate,
            "overall": agreement["overall"],
        }

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        runs = [_run_summary(rid) for rid in store.list_runs()]
        return _TEMPLATES.TemplateResponse(
            request,
            "dashboard.html",
            {"runs": runs, "grader_id": grader_id, "kappa_min": kappa_min, "fraction": fraction},
        )

    @app.get("/calibrate/{run_id}", response_class=HTMLResponse)
    def calibrate_run(request: Request, run_id: str):
        _guard_id(run_id, "run_id")
        sample = _sample_for(run_id)
        graded = calib_store.graded_keys(run_id)
        rows = [
            {"key": _key_str(k), "case_id": k[0], "perturbation_id": k[1],
             "graded": k in graded}
            for k in sample
        ]
        total = len(rows)
        completed = sum(1 for r in rows if r["graded"])
        return _TEMPLATES.TemplateResponse(
            request,
            "calibrate_list.html",
            {"run_id": run_id, "rows": rows, "total": total, "completed": completed},
        )

    @app.get("/calibrate/{run_id}/unit", response_class=HTMLResponse)
    def calibrate_unit(request: Request, run_id: str, key: str):
        _guard_id(run_id, "run_id")
        content_key = _parse_key(key)
        documents = _documents_for(run_id)
        gens = {(g.case_id, g.perturbation_id, g.sample_idx): g for g in store.read_generations(run_id)}
        gen = gens.get(content_key)
        sample = _sample_for(run_id)
        graded = calib_store.graded_keys(run_id)
        return _TEMPLATES.TemplateResponse(
            request,
            "calibrate_unit.html",
            {
                "run_id": run_id,
                "key": key,
                "case_id": content_key[0],
                "perturbation_id": content_key[1],
                "document": documents.get(content_key, ""),
                "reference": _reference_output_for(run_id, content_key[0]),
                "output": gen.raw_output if gen else "(generation not found)",
                "items": pack.rubric.items,
                "has_next": _next_ungraded_key(run_id, content_key) is not None,
                "completed": len(graded & set(sample)),
                "total": len(sample),
            },
        )

    @app.post("/calibrate/{run_id}/unit")
    async def submit_unit(request: Request, run_id: str):
        _guard_id(run_id, "run_id")
        form = await request.form()
        content_key = _parse_key(str(form["key"]))
        item_scores: dict[str, float] = {}
        for item in pack.rubric.items:
            field = f"score__{item.id}"
            if field in form and str(form[field]) != "":
                item_scores[item.id] = float(str(form[field]))
        grade = HumanGrade(
            run_id=run_id,
            case_id=content_key[0],
            perturbation_id=content_key[1],
            sample_idx=content_key[2],
            grader_id=grader_id,
            item_scores=item_scores,
            note=str(form.get("note", "")),
            created_at=clock(),
        )
        calib_store.append_human_grade(grade)
        if str(form.get("after", "")) == "next":
            nxt = _next_ungraded_key(run_id, content_key)
            if nxt is not None:
                return RedirectResponse(
                    url=f"/calibrate/{run_id}/unit?key={quote(nxt, safe='')}",
                    status_code=303,
                )
        return RedirectResponse(url=f"/calibrate/{run_id}", status_code=303)

    @app.get("/agreement/{run_id}", response_class=HTMLResponse)
    def agreement_view(request: Request, run_id: str):
        _guard_id(run_id, "run_id")
        agreement = compute_agreement(
            store.read_grades(run_id), calib_store.read_human_grades(run_id)
        )
        gate = evaluate_gate(agreement, kappa_min)
        return _TEMPLATES.TemplateResponse(
            request,
            "agreement.html",
            {"run_id": run_id, "agreement": agreement, "gate": gate, "kappa_min": kappa_min},
        )

    # ---- adjudication (per-case gold authoring; blind mode) ---------------

    @app.get("/adjudicate", response_class=HTMLResponse)
    def adjudicate_list(request: Request):
        done = adjudicated_case_ids(pack_dir) if pack_dir else set()
        rows = [
            {"case_id": c.case_id, "adjudicated": c.case_id in done}
            for c in sorted(pack.cases, key=lambda c: c.case_id)
        ]
        total = len(rows)
        completed = sum(1 for r in rows if r["adjudicated"])
        return _TEMPLATES.TemplateResponse(
            request,
            "adjudicate_list.html",
            {
                "rows": rows,
                "writable": pack_dir is not None,
                "total": total,
                "completed": completed,
            },
        )

    @app.get("/adjudicate/{case_id}", response_class=HTMLResponse)
    def adjudicate_case(request: Request, case_id: str):
        _guard_id(case_id, "case_id")
        case = pack.case(case_id)
        existing = _load_adjudication(case_id)
        elements = []
        if case:
            for spec in pack.case_schema.elements:
                val = case.elements.get(spec.name)
                if val is not None:
                    elements.append({
                        "name": spec.name,
                        "label": spec.name.replace("_", " ").title(),
                        "required": spec.required,
                        "value": val,
                    })
        return _TEMPLATES.TemplateResponse(
            request,
            "adjudicate_form.html",
            {
                "case_id": case_id,
                "elements": elements,
                "items": pack.rubric.items,
                "ground_truth": case.ground_truth if case else {},
                "existing": existing,
                "writable": pack_dir is not None,
                "has_next": pack_dir is not None and _next_unadjudicated_case(case_id) is not None,
            },
        )

    @app.post("/adjudicate/{case_id}")
    async def submit_adjudication(request: Request, case_id: str):
        if pack_dir is None:
            return RedirectResponse(url="/adjudicate", status_code=303)
        _guard_id(case_id, "case_id")
        if pack.case(case_id) is None:
            raise HTTPException(status_code=400, detail="unknown case_id")
        form = await request.form()
        values: dict[str, float] = {}
        for item in pack.rubric.items:
            field = f"score__{item.id}"
            if field in form and str(form[field]) != "":
                values[item.id] = float(str(form[field]))
        write_adjudication(
            pack_dir,
            Adjudication(
                case_id=case_id,
                adjudicated_by=grader_id,
                adjudicated_at=clock(),
                values=values,
            ),
        )
        if str(form.get("after", "")) == "next":
            nxt = _next_unadjudicated_case(case_id)
            if nxt is not None:
                return RedirectResponse(url=f"/adjudicate/{nxt}", status_code=303)
        return RedirectResponse(url="/adjudicate", status_code=303)

    return app
