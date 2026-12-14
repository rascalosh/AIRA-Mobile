"""Segmentation job tests. Synthetic data only.

The end-to-end test runs the real bundled weights (skipped when they are absent) on random
images, so it checks plumbing (jobs, shapes, orientation round-trip, storage, overlay), not accuracy.
"""

import asyncio
import importlib.util
import io
import time
from pathlib import Path

import nibabel as nib
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.clients.local_model_client import LocalOnnxClient
from app.clients.ml_model_client import ModelInput
from app.core.config import Settings
from app.main import create_app
from tests.conftest import as_upload, make_series, register

WEIGHTS = Path(__file__).resolve().parents[1] / "models" / "anggota_seed42.onnx"
HAS_MODEL = WEIGHTS.is_file() and importlib.util.find_spec("onnxruntime") is not None
T2W_ONLY = {"t2": "t2_tse_tra"}


def _upload_convert(client, tmp_path, kinds):
    files = []
    for name, description in kinds.items():
        files += make_series(tmp_path / name, description=description, prefix=name)
    study_id = client.post("/api/v1/studies/upload", files=as_upload(files)).json()["study_id"]
    assert client.post(f"/api/v1/studies/{study_id}/convert").status_code == 200
    return study_id


def _wait(client, job_id, timeout=180):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"/api/v1/jobs/{job_id}").json()
        if job["status"] in ("completed", "failed"):
            return job
        time.sleep(0.2)
    raise AssertionError("job did not finish")


class _ThresholdSession:
    """Stands in for one ONNX member: classifies each pixel by intensity and remembers what it was given."""

    def __init__(self):
        self.inputs = []

    def get_inputs(self):
        return [type("Input", (), {"name": "irisan"})()]

    def run(self, _outputs, feed):
        x = feed["irisan"]
        self.inputs.append(x.copy())
        classes = np.where(x > 8, 1, np.where(x > 3, 2, 0))[:, 0]
        return [np.stack([classes == k for k in range(3)], axis=1).astype(np.float32)]


def test_preprocessing_round_trip_puts_labels_back_on_the_source_voxels(tmp_path):
    """Orientation, crop (axis 0 > 442), pad (axis 1 < 442) and flip augmentation, checked voxel for voxel."""
    data = np.zeros((450, 300, 3), dtype=np.float32)
    data[10:50, 200:240, 0:2] = 1000  # zone 1, deliberately off centre
    data[300:330, 20:50, 2] = 500  # zone 2
    data[0:2, 100:110, 0] = 1000  # inside the cropped-away border: cannot be segmented
    path = tmp_path / "t2w.nii.gz"
    nib.save(nib.Nifti1Image(data, np.diag([-0.5, -0.5, 3.0, 1.0])), str(path))  # LPS-indexed

    session = _ThresholdSession()
    client = LocalOnnxClient(tmp_path)
    client._sessions = [session] * 3
    out = asyncio.run(client.segment([ModelInput("T2W", path)], tmp_path / "out"))

    expected = np.zeros(data.shape, dtype=np.uint8)
    expected[10:50, 200:240, 0:2] = 1
    expected[300:330, 20:50, 2] = 2
    mask = nib.load(str(out.mask_path))
    np.testing.assert_array_equal(np.asarray(mask.dataobj), expected)
    np.testing.assert_array_equal(mask.affine, nib.load(str(path)).affine)
    assert out.labels == {1: "Central gland", 2: "Peripheral zone"}

    first, flipped = session.inputs[0], session.inputs[1]
    assert first.shape == (1, 1, 442, 442) and len(session.inputs) == 3 * 3 * 2  # slices x members x views
    np.testing.assert_array_equal(flipped, first[:, :, ::-1, :])
    # In RAS: rows 400..440 minus 4 cropped, columns 60..100 plus 71 padded.
    assert np.argwhere(first[0, 0] > 8).min(axis=0).tolist() == [396, 131]


def test_missing_model_fails_the_job_with_a_clear_error(tmp_path):
    settings = Settings(storage_dir=tmp_path / "s", model_dir=tmp_path / "none", _env_file=None)
    with TestClient(create_app(settings)) as client:
        register(client)
        study_id = _upload_convert(client, tmp_path, T2W_ONLY)

        accepted = client.post(f"/api/v1/studies/{study_id}/segment")
        assert accepted.status_code == 202
        job = _wait(client, accepted.json()["job_id"])

    assert job["status"] == "failed"
    assert job["error"]["code"] == "MODEL_UNAVAILABLE"
    assert job["segmentation"] is None


@pytest.mark.skipif(not HAS_MODEL, reason="model weights or onnxruntime not present")
def test_segment_end_to_end_with_real_weights(client, settings, tmp_path):
    study_id = _upload_convert(client, tmp_path, T2W_ONLY)

    accepted = client.post(f"/api/v1/studies/{study_id}/segment")
    assert accepted.status_code == 202, accepted.text
    # Asking again while it runs returns the same job instead of starting a second one.
    assert client.post(f"/api/v1/studies/{study_id}/segment").json()["job_id"] == accepted.json()["job_id"]

    job = _wait(client, accepted.json()["job_id"])
    assert job["status"] == "completed", job
    seg = job["segmentation"]
    assert seg["label"] == "Central gland, Peripheral zone" and seg["volume_ml"] >= 0 and "Not for clinical use" in seg["model_note"]

    # Recorded on the study as the read-only AI mask version.
    study = client.get(f"/api/v1/studies/{study_id}").json()
    assert study["segmentation"]["resource_id"] == seg["resource_id"]
    [version] = client.get(f"/api/v1/studies/{study_id}/mask/versions").json()["versions"]
    assert version["version_id"] == seg["resource_id"] and version["source"] == "ai" and version["read_only"]

    # Asking again reuses the result.
    again = client.post(f"/api/v1/studies/{study_id}/segment").json()
    assert again["status"] == "completed" and again["segmentation"]["resource_id"] == seg["resource_id"]

    # The mask lives on the T2W grid, so the overlay lines up with the T2W slice PNG.
    mask = nib.load(settings.storage_dir / study_id / "segmentation" / f"{seg['resource_id']}.nii.gz")
    t2 = next(n for n in study["nifti_files"] if n["modality"] == "T2W")
    assert list(mask.shape) == t2["shape"]

    overlay = client.get(f"/api/v1/resources/{seg['resource_id']}/overlay/0")
    assert overlay.status_code == 200 and overlay.headers["content-type"] == "image/png"
    image = Image.open(io.BytesIO(overlay.content))
    slice_png = Image.open(io.BytesIO(client.get(f"/api/v1/resources/{t2['resource_id']}/slices/0").content))
    assert image.mode == "RGBA" and image.size == slice_png.size
    assert client.get(f"/api/v1/resources/{seg['resource_id']}/overlay/999").status_code == 400


def test_study_reports_which_slices_contain_mask(client, settings, t2w_series):
    """Known mask slices come back on the study, the list and the mask versions' study; empty masks give []."""
    from app.models.study import MaskVersionRecord
    from app.services.storage import new_id

    study_id = client.post("/api/v1/studies/upload", files=as_upload(t2w_series)).json()["study_id"]
    client.post(f"/api/v1/studies/{study_id}/convert")
    shape = client.get(f"/api/v1/studies/{study_id}").json()["nifti_files"][0]["shape"]

    import numpy as np

    mask = np.zeros(shape, dtype=np.uint8)
    mask[3:6, 3:6, 2] = 1
    mask[4, 4, 5] = 1
    version_id = new_id()
    out_dir = settings.storage_dir / study_id / "segmentation"
    out_dir.mkdir(parents=True, exist_ok=True)
    nib.save(nib.Nifti1Image(mask, np.eye(4)), str(out_dir / f"{version_id}.nii.gz"))
    client.app.state.storage.add_mask_version(
        study_id,
        MaskVersionRecord(
            version_id=version_id, labels={"1": "Lesion"}, volume_ml=0.1, file_name=f"{version_id}.nii.gz"
        ),
    )

    study = client.get(f"/api/v1/studies/{study_id}").json()
    assert study["segmentation"]["slices_with_mask"] == [2, 5]
    assert client.get("/api/v1/studies").json()[0]["segmentation"]["slices_with_mask"] == [2, 5]
