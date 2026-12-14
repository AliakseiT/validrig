# SPDX-License-Identifier: Apache-2.0
"""Adjudication authoring in the review UI (blind mode, writes pack gold)."""

import shutil
from pathlib import Path

from fastapi.testclient import TestClient

from validrig.calibration.store import CalibrationStore
from validrig.packio.loader import load_pack
from validrig.store.runstore import RunStore
from validrig.ui.app import create_app

PACK = Path(__file__).resolve().parent.parent / "packs" / "demo-tumor-board"
CLOCK = lambda: "2026-07-16T00:00:00+00:00"  # noqa: E731


def _client(tmp_path):
    pack_dir = tmp_path / "pack"
    shutil.copytree(PACK, pack_dir)
    pack = load_pack(pack_dir)
    store = RunStore(tmp_path / "runs")
    calib = CalibrationStore(tmp_path / "runs")
    app = create_app(pack, store, calib, grader_id="dr_gold", now=CLOCK, pack_dir=pack_dir)
    return pack_dir, TestClient(app)


def test_adjudicate_list_shows_cases(tmp_path):
    _, client = _client(tmp_path)
    r = client.get("/adjudicate")
    assert r.status_code == 200
    assert "C001" in r.text


def test_adjudicate_form_is_blind(tmp_path):
    _, client = _client(tmp_path)
    r = client.get("/adjudicate/C001")
    assert r.status_code == 200
    # blind: the source document is shown, but no model-output panel
    assert "Source document" in r.text
    assert "System-under-test output" not in r.text  # that panel is calibration-only
    assert "STRUCTURED SUMMARY" not in r.text  # no fake-model output content
    # rubric items present to grade
    assert "item_diagnosis" in r.text


def test_posting_adjudication_writes_pack_gold(tmp_path):
    pack_dir, client = _client(tmp_path)
    # overwrite C001's gold via the UI
    resp = client.post("/adjudicate/C001", data={
        "score__item_diagnosis": "1.0",
        "score__item_molecular": "0.0",
        "score__item_staging": "1.0",
    })
    assert resp.status_code == 200  # followed redirect to the list

    # the pack now loads with the new adjudication (referential integrity holds)
    pack = load_pack(pack_dir)
    adj = pack.adjudication("C001")
    assert adj is not None
    assert adj.adjudicated_by == "dr_gold"
    assert adj.values["item_molecular"] == 0.0


def test_read_only_when_no_pack_dir(tmp_path):
    pack = load_pack(PACK)
    store = RunStore(tmp_path / "runs")
    calib = CalibrationStore(tmp_path / "runs")
    app = create_app(pack, store, calib, grader_id="dr_gold", now=CLOCK)  # no pack_dir
    client = TestClient(app)
    r = client.get("/adjudicate")
    assert "Read-only" in r.text
    # a post is a no-op redirect, writes nothing
    resp = client.post("/adjudicate/C001", data={"score__item_diagnosis": "1.0"})
    assert resp.status_code == 200


def test_adjudicate_list_shows_progress(tmp_path):
    _, client = _client(tmp_path)
    r = client.get("/adjudicate")
    assert r.status_code == 200
    # the demo pack has 3 cases, all pre-adjudicated
    assert "3 / 3" in r.text
    assert "<progress" in r.text


def test_adjudicate_form_shows_grading_instructions(tmp_path):
    _, client = _client(tmp_path)
    r = client.get("/adjudicate/C001")
    assert r.status_code == 200
    # grading_instructions from the rubric should appear
    assert "Score 1.0 if the output names the histological diagnosis" in r.text


def test_adjudicate_form_shows_ground_truth_evidence(tmp_path):
    _, client = _client(tmp_path)
    r = client.get("/adjudicate/C001")
    assert r.status_code == 200
    assert "Reference evidence" in r.text
    assert "invasive adenocarcinoma" in r.text
    assert "EGFR" in r.text
    assert "cT2N1M0" in r.text


def test_adjudicate_form_shows_elements_with_labels(tmp_path):
    _, client = _client(tmp_path)
    r = client.get("/adjudicate/C001")
    assert r.status_code == 200
    # element names humanised as labels
    assert "Pathology Report" in r.text
    assert "Molecular Report" in r.text


def test_adjudicate_form_prefills_existing_values(tmp_path):
    _, client = _client(tmp_path)
    r = client.get("/adjudicate/C001")
    assert r.status_code == 200
    # C001's existing adjudication has item_diagnosis=1.0, item_molecular=1.0, item_staging=1.0
    # the pass radio for item_diagnosis should be checked
    assert 'name="score__item_diagnosis" value="1.0"' in r.text
    assert "checked" in r.text


def test_re_opening_adjudication_reflects_newly_saved_values(tmp_path):
    _, client = _client(tmp_path)
    post = client.post("/adjudicate/C001", data={
        "score__item_diagnosis": "1.0",
        "score__item_molecular": "0.0",
        "score__item_staging": "1.0",
    })
    assert post.status_code == 200

    # Re-open C001 on the same TestClient without restarting/reloading pack
    r = client.get("/adjudicate/C001")
    assert r.status_code == 200
    fail_radio = r.text.split('name="score__item_molecular" value="0"')[1].split(">")[0]
    assert "checked" in fail_radio
    pass_radio = r.text.split('name="score__item_molecular" value="1.0"')[1].split(">")[0]
    assert "checked" not in pass_radio


def test_adjudicate_save_and_next_advances_to_next_unadjudicated(tmp_path):
    pack_dir, client = _client(tmp_path)
    (pack_dir / "rubric" / "adjudication" / "C001.json").unlink()
    (pack_dir / "rubric" / "adjudication" / "C002.json").unlink()

    form = client.get("/adjudicate/C001")
    assert form.status_code == 200
    assert "Save &amp; next" in form.text

    resp1 = client.post(
        "/adjudicate/C001",
        data={
            "score__item_diagnosis": "1.0",
            "score__item_molecular": "1.0",
            "score__item_staging": "1.0",
            "after": "next",
        },
        follow_redirects=False,
    )
    assert resp1.status_code == 303
    assert resp1.headers["location"] == "/adjudicate/C002"

    resp2 = client.post(
        "/adjudicate/C002",
        data={
            "score__item_diagnosis": "1.0",
            "score__item_molecular": "1.0",
            "score__item_staging": "1.0",
            "after": "next",
        },
        follow_redirects=False,
    )
    assert resp2.status_code == 303
    assert resp2.headers["location"] == "/adjudicate"
