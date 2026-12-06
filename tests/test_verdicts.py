"""The verdict database: every watcher look, its pictures, and the owner's right/wrong label."""
import json

import pytest

from printer_control import verdicts as vd
from printer_control.watcher import Verdict

FRAMES = {"printer": b"jpeg-p", "webcam (shot 1 of 2)": b"jpeg-w1", "webcam (shot 2 of 2)": b"jpeg-w2"}
STATUS = {"file": "caps", "layer": 40, "total_layers": 200, "progress_percent": 20}


def look(db, t=1000, verdict=Verdict("ok", 0.9, "Clean layers.", failure_mode="none", seen_in=[],
                                      visibility="good"), **kw):
    args = dict(time=t, trigger="scheduled", frames=FRAMES, status=STATUS, detector_score=0.12,
                verdict=verdict, error=None, model="claude-opus-5-5", prompt_version="abc123")
    return db.record(**{**args, **kw})


@pytest.fixture
def db(tmp_path):
    return vd.VerdictDB(tmp_path / "verdicts")


def test_a_look_is_stored_with_its_verdict_job_and_pictures(db):
    i = look(db)
    [row] = db.recent()
    assert row["id"] == i and row["time"] == 1000 and row["trigger"] == "scheduled"
    assert (row["job"], row["layer"], row["detector_score"]) == ("caps", 40, 0.12)
    assert (row["verdict"], row["confidence"], row["reason"]) == ("ok", 0.9, "Clean layers.")
    assert (row["model"], row["prompt_version"], row["label"]) == ("claude-opus-5-5", "abc123", None)
    assert [p["label"] for p in row["photos"]] == list(FRAMES)
    assert db.photo_file(row["photos"][1]["file"]).read_bytes() == b"jpeg-w1"


def test_a_look_with_no_verdict_keeps_the_error(db):
    look(db, verdict=None, error="API down")
    [row] = db.recent()
    assert row["verdict"] is None and row["error"] == "API down" and len(row["photos"]) == 3


def test_the_owner_labels_a_look_right_wrong_or_unsure_and_can_clear_it(db):
    i = look(db)
    db.label(i, "wrong", "it was a brim")
    assert db.get(i)["label"] == "wrong" and db.get(i)["note"] == "it was a brim"
    db.label(i, "right")
    assert db.get(i)["label"] == "right" and db.get(i)["note"] == ""
    db.label(i, None)
    assert db.get(i)["label"] is None


def test_bad_labels_and_unknown_looks_are_refused(db):
    i = look(db)
    with pytest.raises(ValueError):
        db.label(i, "maybe")
    with pytest.raises(KeyError):
        db.label(i + 99, "right")


def test_old_unlabelled_pictures_are_pruned_but_labelled_ones_and_all_rows_stay(tmp_path):
    db = vd.VerdictDB(tmp_path / "v", keep_photos=2)
    first = look(db, t=1)
    db.label(first, "wrong")
    second = look(db, t=2)
    look(db, t=3)
    look(db, t=4)
    rows = {r["id"]: r for r in db.recent(10)}
    assert len(rows) == 4
    assert len(rows[first]["photos"]) == 3                 # labelled: the dataset keeps it
    assert rows[second]["photos"] == []                    # oldest unlabelled: pruned
    assert len(list((tmp_path / "v" / "photos").iterdir())) == 9


def test_recent_is_newest_first_and_limited(db):
    for t in (1, 2, 3):
        look(db, t=t)
    assert [r["time"] for r in db.recent(2)] == [3, 2]


def test_export_writes_pictures_and_a_manifest_the_eval_tool_can_read(db, tmp_path):
    i = look(db)
    db.label(i, "right", "good call")
    look(db, t=2000, verdict=None, error="timeout")
    out = tmp_path / "export"
    n = db.export(out, labelled_only=True)
    manifest = json.loads((out / "manifest.json").read_text())
    assert n == 1 and [m["id"] for m in manifest["looks"]] == [i]
    m = manifest["looks"][0]
    assert m["label"] == "right" and m["status"]["layer"] == 40
    assert sorted(p["file"] for p in m["photos"]) == sorted(p.name for p in (out / "photos").iterdir())


def test_the_database_survives_a_restart(tmp_path):
    i = look(vd.VerdictDB(tmp_path / "v"))
    vd.VerdictDB(tmp_path / "v").label(i, "right")
    assert vd.VerdictDB(tmp_path / "v").get(i)["label"] == "right"


def test_photo_file_refuses_paths(db):
    look(db)
    assert db.photo_file("../verdicts.db") is None and db.photo_file("nope.jpg") is None


# ---------- the scorecard: how often the watcher was right, from the owner's labels ----------

def scored(db, verdict, label, trigger="scheduled", mode="none", model="m1", version="v1", t=1000):
    v = Verdict(verdict, 0.9, "r", failure_mode=mode, seen_in=[], visibility="good")
    i = db.record(time=t, trigger=trigger, frames={"p": b"x"}, status={"file": "f", "layer": 5}, detector_score=0.1,
                  verdict=v, model=model, prompt_version=version)
    if label:
        db.label(i, label)
    return i


def test_with_no_ratings_there_is_no_accuracy_only_counts(db):
    scored(db, "ok", None)
    sc = db.scorecard()
    assert sc["looks"] == 1 and sc["rated"] == 0 and sc["accuracy"] is None and sc["unsure"] == 0


def test_accuracy_is_right_over_right_plus_wrong_and_unsure_is_left_out(db):
    for _ in range(3):
        scored(db, "ok", "right")
    scored(db, "failed", "wrong")
    scored(db, "watch", "unsure")
    scored(db, "ok", None)
    sc = db.scorecard()
    assert (sc["looks"], sc["rated"], sc["right"], sc["wrong"], sc["unsure"]) == (6, 4, 3, 1, 1)
    assert sc["accuracy"] == 0.75


def test_false_alarms_are_failed_or_watch_looks_rated_wrong_and_misses_are_ok_looks_rated_wrong(db):
    scored(db, "failed", "wrong")
    scored(db, "watch", "wrong")
    scored(db, "failed", "right")
    scored(db, "ok", "wrong")
    scored(db, "ok", "right")
    sc = db.scorecard()
    assert sc["false_alarms"] == 2 and sc["misses"] == 1
    assert sc["by_verdict"]["failed"] == {"rated": 2, "right": 1, "wrong": 1}
    assert sc["by_verdict"]["ok"] == {"rated": 2, "right": 1, "wrong": 1}
    assert "watch" in sc["by_verdict"]


def test_it_breaks_down_by_why_the_look_happened_and_by_model_and_prompt(db):
    scored(db, "ok", "right", trigger="scheduled")
    scored(db, "failed", "wrong", trigger="detector")
    scored(db, "ok", "right", trigger="first-layer", model="m2", version="v2")
    scored(db, "ok", "wrong", trigger="first-layer", model="m2", version="v2")
    sc = db.scorecard()
    assert sc["by_trigger"]["detector"] == {"rated": 1, "right": 0, "wrong": 1}
    assert sc["by_trigger"]["first-layer"] == {"rated": 2, "right": 1, "wrong": 1}
    assert sc["by_model"] == [{"model": "m1", "prompt_version": "v1", "rated": 2, "right": 1, "wrong": 1},
                              {"model": "m2", "prompt_version": "v2", "rated": 2, "right": 1, "wrong": 1}]


def test_looks_with_no_verdict_are_counted_but_never_scored(db):
    db.record(time=1, trigger="scheduled", frames={"p": b"x"}, status={}, detector_score=None, verdict=None,
              error="API down")
    sc = db.scorecard()
    assert sc["looks"] == 1 and sc["rated"] == 0 and sc["by_verdict"] == {}


def test_a_label_the_scorecard_does_not_know_is_ignored_not_a_crash(db):
    i = scored(db, "ok", "right")
    db._db.execute("UPDATE labels SET label = 'weird' WHERE look_id = ?", (i,))
    db._db.commit()
    sc = db.scorecard()
    assert sc["rated"] == 0 and sc["accuracy"] is None
