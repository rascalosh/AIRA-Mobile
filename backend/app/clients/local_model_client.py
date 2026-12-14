"""In-process implementation of the ML adapter (spec §10): the prostate zone ensemble, run with onnxruntime.

Model by Benedict Amadeus Sandro (103840): ProstateUNet2D, three-member softmax ensemble with left-right flip TTA,
trained on Prostate158 (T2W only). Classes: 0 background, 1 central gland, 2 peripheral zone.

Preprocessing must match training exactly: reorient to RAS (no interpolation), clip the whole volume to its
0.5 / 99.5 percentiles and z-score it, centre crop/pad each axial slice to 442x442 (padding with the volume minimum),
no resampling. The mask is mapped back onto the source T2W grid.
"""

import asyncio
import hashlib
import logging
import threading
from pathlib import Path

import nibabel as nib
import numpy as np
from nibabel import orientations as ori

from app.clients.ml_model_client import MLModelClient, ModelInput, SegmentationOutput
from app.core import errors

logger = logging.getLogger(__name__)

# File name -> SHA-256 of the frozen weights. All members are needed to reproduce the reported accuracy.
MEMBERS = {
    "anggota_seed42.onnx": "6b54358e5a26cd5b4abdc0888ede76b8662afa7889552301a3525c7a3d0bdb6c",
    "anggota_seed43.onnx": "e739def1229827dc531b5fc767f8229fa400d6f049f776b30b8eff5c79c3ca72",
    "anggota_seed44.onnx": "2f1a25902d34149c638900dfe85125d0404d97302fe9b1b9b89684d0e6781443",
}
LABELS = {1: "Central gland", 2: "Peripheral zone"}
PLANE = (442, 442)
_RAS = ori.axcodes2ornt(("R", "A", "S"))


def normalise(volume: np.ndarray) -> np.ndarray:
    """Per volume (not per slice): clip to the 0.5/99.5 percentiles, then z-score the clipped values."""
    low, high = np.percentile(volume, (0.5, 99.5))
    clipped = np.clip(volume, low, high)
    return ((clipped - clipped.mean()) / (clipped.std() + 1e-8)).astype(np.float32)


def crop_pad(volume: np.ndarray, plane: tuple[int, int], fill) -> np.ndarray:
    """Centre crop or pad the two in-plane axes to `plane`. Calling it again with the original size undoes it
    (cropped-away voxels come back as `fill`)."""
    out = np.full((*plane, volume.shape[2]), fill, volume.dtype)
    source, target = [], []
    for have, want in zip(volume.shape[:2], plane):
        n = min(have, want)
        start, offset = (have - n) // 2, (want - n) // 2
        source.append(slice(start, start + n))
        target.append(slice(offset, offset + n))
    out[tuple(target)] = volume[tuple(source)]
    return out


class LocalOnnxClient(MLModelClient):
    def __init__(self, model_dir: Path) -> None:
        self.model_dir = Path(model_dir)
        self._sessions: list | None = None
        self._lock = threading.Lock()

    def _load(self) -> list:
        with self._lock:
            if self._sessions is None:
                members = []
                for name, digest in MEMBERS.items():
                    path = self.model_dir / name
                    if not path.is_file():
                        raise errors.model_unavailable()
                    weights = path.read_bytes()
                    if hashlib.sha256(weights).hexdigest() != digest:
                        logger.warning("Model file %s does not match its expected checksum", name)
                        raise errors.model_unavailable()
                    members.append(weights)

                import onnxruntime  # imported here so the API (and its tests) start without loading the runtime

                self._sessions = [
                    onnxruntime.InferenceSession(w, providers=["CPUExecutionProvider"]) for w in members
                ]
            return self._sessions

    async def health(self) -> bool:
        return all((self.model_dir / name).is_file() for name in MEMBERS)

    async def segment(self, inputs: list[ModelInput], output_dir: Path) -> SegmentationOutput:
        return await asyncio.to_thread(self._segment, inputs, output_dir)

    def _segment(self, inputs: list[ModelInput], output_dir: Path) -> SegmentationOutput:
        sessions = self._load()
        source = nib.load(str(next(i.nifti_path for i in inputs if i.modality == "T2W")))
        if len(source.shape) == 4:
            source = nib.funcs.four_to_three(source)[0]
        canonical = nib.as_closest_canonical(source)
        volume = normalise(np.nan_to_num(canonical.get_fdata(dtype=np.float32)))
        padded = crop_pad(volume, PLANE, volume.min())

        labels = np.zeros(padded.shape, dtype=np.uint8)
        # ponytail: one slice per pass keeps memory flat; batch the slices if CPU time becomes the problem.
        for z in range(padded.shape[2]):
            x = padded[:, :, z][None, None]  # [1, 1, H, W] with H = RAS axis 0 (left-right)
            flipped = np.ascontiguousarray(x[:, :, ::-1, :])
            total = 0
            for session in sessions:
                name = session.get_inputs()[0].name
                total = total + session.run(None, {name: x})[0]
                total = total + session.run(None, {name: flipped})[0][:, :, ::-1, :]
            labels[:, :, z] = total[0].argmax(axis=0)  # argmax of the sum is the argmax of the mean

        mask = crop_pad(labels, volume.shape[:2], 0)
        mask = ori.apply_orientation(mask, ori.ornt_transform(_RAS, ori.io_orientation(source.affine)))

        output_dir.mkdir(parents=True, exist_ok=True)
        mask_path = output_dir / "mask.nii.gz"
        out = nib.Nifti1Image(np.ascontiguousarray(mask), source.affine)
        out.set_data_dtype(np.uint8)
        nib.save(out, str(mask_path))
        return SegmentationOutput(mask_path=mask_path, labels=dict(LABELS))
