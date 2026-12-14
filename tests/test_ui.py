# SPDX-License-Identifier: Apache-2.0
"""Calibration UI: verifies the endpoints, storage, and the loop closing.

Tests the DATA PATH (endpoints, human-grade persistence, agreement, gate) fully
offline via TestClient. It does NOT verify that the workflow is right for a
clinician — that UX review is out of scope here.
"""

from pathlib import Path
import json
import shutil

from fastapi.testclient import TestClient

from validrig.calibration.store import CalibrationStore
from validrig.execute import run_battery
from validrig.packio.loader import load_pack
from validrig.store.runstore import RunStore
from validrig.ui.app import create_app

PACK = Path(__file__).resolve().parent.parent / "packs" / "demo-tumor-board"
CLOCK = lambda: "2026-07-16T00:00:00+00:00"  # noqa: E731


def _setup(tmp_path):
    pack = load_pack(PACK)
    store = RunStore(tmp_path / "runs")
    res = run_battery(pack, "smoke", store, seed=1, now=CLOCK)[0]
    calib = CalibrationStore(tmp_path / "runs")
    app = create_app(pack, store, calib, grader_id="dr_test", now=CLOCK)
    return pack, store, calib, res.run_id, TestClient(app)


def _post_grade(client, run_id, grade, transform):
    key = f"{grade.case_id}::{grade.perturbation_id}::{grade.sample_idx}"
    data = {"key": key, "note": ""}
    for item_id, score in grade.item_scores.items():
        data[f"score__{item_id}"] = str(transform(score))
    return client.post(f"/calibrate/{run_id}/unit", data=data)


def test_dashboard_lists_the_run(tmp_path):
    _, _, _, run_id, client = _setup(tmp_path)
    r = client.get("/")
    assert r.status_code == 200
    assert run_id in r.text
    assert "Calibration dashboard" in r.text


def test_calibrate_list_and_unit_form(tmp_path):
    pack, _, _, run_id, client = _setup(tmp_path)
    r = client.get(f"/calibrate/{run_id}")
    assert r.status_code == 200
    # unit form renders the rubric items
    r2 = client.get(
        f"/calibrate/{run_id}/unit",
        params={"key": "C001::ablation:none|format:structured::0"},
    )
    assert r2.status_code == 200
    for item in pack.rubric.items:
        assert item.id in r2.text


def test_calibrate_unit_form_shows_grading_instructions(tmp_path):
    pack, _, _, run_id, client = _setup(tmp_path)
    r = client.get(
        f"/calibrate/{run_id}/unit",
        params={"key": "C001::ablation:none|format:structured::0"},
    )
    assert r.status_code == 200
    assert "Score 1.0 if the output names the histological diagnosis" in r.text


def test_posting_a_grade_persists_to_calibration_store(tmp_path):
    _, store, calib, run_id, client = _setup(tmp_path)
    grade = store.read_grades(run_id)[0]
    resp = _post_grade(client, run_id, grade, transform=lambda s: s)
    assert resp.status_code == 200  # followed the 303 redirect back to the list
    human = calib.read_human_grades(run_id)
    assert len(human) == 1
    assert human[0].grader_id == "dr_test"


def test_loop_closes_gate_passes_when_human_agrees(tmp_path):
    _, store, _, run_id, client = _setup(tmp_path)
    for grade in store.read_grades(run_id)[:12]:
        _post_grade(client, run_id, grade, transform=lambda s: s)  # agree exactly
    r = client.get(f"/agreement/{run_id}")
    assert r.status_code == 200
    assert 'pill pass' in r.text
    assert "report issuance blocked" not in r.text


def test_loop_closes_gate_blocks_when_human_disagrees(tmp_path):
    _, store, _, run_id, client = _setup(tmp_path)
    # human gives the opposite binary label on every item (scores are 0/1)
    for grade in store.read_grades(run_id)[:12]:
        _post_grade(client, run_id, grade, transform=lambda s: 0.0 if s > 0 else 1.0)
    r = client.get(f"/agreement/{run_id}")
    assert r.status_code == 200
    assert 'pill block' in r.text
    assert "report issuance blocked" in r.text


def test_never_binds_all_interfaces_by_default():
    # the CLI default host must be localhost, not 0.0.0.0 (PHI on a hospital LAN)
    from validrig.cli import build_parser

    args = build_parser().parse_args(["ui", "packs/demo-tumor-board"])
    assert args.host == "127.0.0.1"


def test_calibrate_unit_shows_local_recorded_reference(tmp_path):
    pack_dir = tmp_path / "pack"
    shutil.copytree(PACK, pack_dir)
    case_path = pack_dir / "casebank" / "cases" / "C001.json"
    case = json.loads(case_path.read_text(encoding="utf-8"))
    case["references"] = {"reference_output": "references/C001.json"}
    case_path.write_text(json.dumps(case), encoding="utf-8")
    reference_dir = pack_dir / "references"
    reference_dir.mkdir()
    (reference_dir / "C001.json").write_text(
        json.dumps({"output": "historical 44ai response"}), encoding="utf-8"
    )

    pack = load_pack(pack_dir)
    store = RunStore(tmp_path / "runs")
    result = run_battery(pack, "smoke", store, seed=1, now=CLOCK)[0]
    client = TestClient(
        create_app(
            pack,
            store,
            CalibrationStore(tmp_path / "runs"),
            grader_id="dr_test",
            now=CLOCK,
            pack_dir=pack_dir,
        )
    )

    response = client.get(
        f"/calibrate/{result.run_id}/unit",
        params={"key": "C001::ablation:none|format:structured::0"},
    )
    assert response.status_code == 200
    assert "Recorded reference output" in response.text
    assert "historical 44ai response" in response.text


def test_calibrate_list_shows_progress(tmp_path):
    from validrig.calibration.sample import select_calibration_sample

    pack, store, _, run_id, client = _setup(tmp_path)
    gens = store.read_generations(run_id)
    sample = select_calibration_sample(
        [(g.case_id, g.perturbation_id, g.sample_idx) for g in gens],
        pack.judge.calibration_fraction,
        seed=1,
    )
    r = client.get(f"/calibrate/{run_id}")
    assert r.status_code == 200
    assert f"0 / {len(sample)}" in r.text
    assert "<progress" in r.text


def test_calibrate_save_and_next_advances_to_next_ungraded(tmp_path):
    from urllib.parse import unquote

    from validrig.calibration.sample import select_calibration_sample

    pack, store, _, run_id, client = _setup(tmp_path)
    gens = store.read_generations(run_id)
    sample = select_calibration_sample(
        [(g.case_id, g.perturbation_id, g.sample_idx) for g in gens],
        pack.judge.calibration_fraction,
        seed=1,
    )
    assert len(sample) >= 2
    grades_by_key = {(g.case_id, g.perturbation_id, g.sample_idx): g for g in store.read_grades(run_id)}

    def submit_next(key_tuple):
        grade = grades_by_key[key_tuple]
        data = {
            "key": f"{key_tuple[0]}::{key_tuple[1]}::{key_tuple[2]}",
            "note": "",
            "after": "next",
        }
        for item_id, score in grade.item_scores.items():
            data[f"score__{item_id}"] = str(score)
        return client.post(f"/calibrate/{run_id}/unit", data=data, follow_redirects=False)

    # First unit -> redirects to second sampled unit
    resp = submit_next(sample[0])
    assert resp.status_code == 303
    expected_second = f"{sample[1][0]}::{sample[1][1]}::{sample[1][2]}"
    assert resp.headers["location"].startswith(f"/calibrate/{run_id}/unit?key=")
    assert unquote(resp.headers["location"].split("key=", 1)[1]) == expected_second

    # Grade remaining units except the last
    for k in sample[1:-1]:
        r = submit_next(k)
        assert r.status_code == 303

    # Last unit -> no more pending units, returns to list
    last_resp = submit_next(sample[-1])
    assert last_resp.status_code == 303
    assert last_resp.headers["location"] == f"/calibrate/{run_id}"
