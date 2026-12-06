"""upload_model: a model Claude designed in its own sandbox, sent as text, lands on the print server."""
import base64
import gzip
import struct
import zipfile
import io

import pytest

from printer_control import models
from test_bambu_tools import FakePrinter, toolbox
from ziputil import put


def binary_stl(n: int = 3) -> bytes:
    return b"\0" * 80 + struct.pack("<I", n) + b"\x01" * (50 * n)


ASCII_STL = "solid t\nfacet normal 0 0 1\nouter loop\nvertex 0 0 0\nvertex 1 0 0\nvertex 0 1 0\nendloop\nendfacet\nendsolid t\n"
OBJ = "v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n"


def gz64(data: bytes) -> str:
    return base64.b64encode(gzip.compress(data)).decode()


def upload(tmp_path):
    return toolbox(FakePrinter(), work=tmp_path)["upload_model"]


def test_gzip_base64_binary_stl_is_saved_byte_identical(tmp_path):
    data = binary_stl()
    out = upload(tmp_path)("arm-v1.stl", gz64(data))
    assert out.startswith("Saved: arm-v1.stl") and "slice_model" in out
    assert (tmp_path / "models" / "arm-v1.stl").read_bytes() == data
    assert not list((tmp_path / "models").glob(".*.part"))


def test_plain_base64_is_saved(tmp_path):
    data = binary_stl(5)
    out = upload(tmp_path)("a.stl", base64.b64encode(data).decode(), "base64")
    assert out.startswith("Saved: a.stl")
    assert (tmp_path / "models" / "a.stl").read_bytes() == data


def test_text_ascii_stl_and_obj_are_saved(tmp_path):
    up = upload(tmp_path)
    assert up("a.stl", ASCII_STL, "text").startswith("Saved")
    assert (tmp_path / "models" / "a.stl").read_text() == ASCII_STL
    assert up("b.obj", OBJ, "text").startswith("Saved")


def test_text_refused_for_3mf(tmp_path):
    assert upload(tmp_path)("a.3mf", "PK", "text").startswith("Failed")


def test_bad_base64_fails_without_raising(tmp_path):
    out = upload(tmp_path)("a.stl", "!!! not base64 !!!", "base64")
    assert out.startswith("Failed") and not (tmp_path / "models" / "a.stl").exists()


def test_bad_gzip_fails_without_raising(tmp_path):
    out = upload(tmp_path)("a.stl", base64.b64encode(b"definitely not gzip").decode())
    assert out.startswith("Failed") and "gzip" in out.lower()


def test_unknown_encoding_fails(tmp_path):
    assert upload(tmp_path)("a.stl", "x", "rot13").startswith("Failed")


def test_gzip_bomb_over_the_cap_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(models, "MAX_BYTES", 1000)
    bomb = gz64(b"\0" * 1_000_000)
    out = upload(tmp_path)("a.stl", bomb)
    assert out.startswith("Failed") and "over" in out
    assert not (tmp_path / "models" / "a.stl").exists()


def test_plain_base64_over_the_cap_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(models, "MAX_BYTES", 1000)
    out = upload(tmp_path)("a.stl", base64.b64encode(binary_stl(100)).decode(), "base64")
    assert out.startswith("Failed") and "over" in out


def test_wrong_extension_refused(tmp_path):
    out = upload(tmp_path)("run.exe", gz64(b"MZ"))
    assert out.startswith("Failed") and ".stl" in out


def test_path_traversal_name_is_flattened_or_refused(tmp_path):
    out = upload(tmp_path)("../../evil.stl", gz64(binary_stl()))
    assert (tmp_path / "models" / "evil.stl").exists()
    assert not (tmp_path.parent / "evil.stl").exists()
    assert "evil.stl" in out
    assert upload(tmp_path)("../..", gz64(binary_stl())).startswith("Failed")


def test_binary_stl_with_wrong_length_refused(tmp_path):
    out = upload(tmp_path)("a.stl", gz64(binary_stl(3) + b"extra"))
    assert out.startswith("Failed") and "triangle" in out
    assert not (tmp_path / "models" / "a.stl").exists()


def test_ascii_stl_without_facets_refused(tmp_path):
    assert upload(tmp_path)("a.stl", "solid empty\nendsolid\n", "text").startswith("Failed")


def test_3mf_that_is_not_a_zip_refused(tmp_path):
    assert upload(tmp_path)("a.3mf", gz64(b"this is not a zip")).startswith("Failed")


def test_real_3mf_is_saved(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        put(z, "3D/3dmodel.model", "<model/>")
    assert upload(tmp_path)("a.3mf", gz64(buf.getvalue())).startswith("Saved")


def test_obj_without_faces_refused(tmp_path):
    assert upload(tmp_path)("a.obj", "v 0 0 0\n", "text").startswith("Failed")


def test_empty_content_refused(tmp_path):
    assert upload(tmp_path)("a.stl", "", "base64").startswith("Failed")
    assert upload(tmp_path)("a.stl", gz64(b"")).startswith("Failed")


def test_overwrite_says_replaced(tmp_path):
    up = upload(tmp_path)
    assert up("a.stl", gz64(binary_stl(2))).startswith("Saved")
    out = up("a.stl", gz64(binary_stl(4)))
    assert out.startswith("Replaced: a.stl")
    assert (tmp_path / "models" / "a.stl").read_bytes() == binary_stl(4)


def test_tool_absent_without_a_work_folder():
    assert "upload_model" not in toolbox(FakePrinter(), work=None)
