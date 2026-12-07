"""Local person/vehicle/animal check, gated on what actually moved.

YOLOX-nano (Apache-2.0, ~3.6 MB ONNX) on onnxruntime, CPU only. A night of
snapshots is a few dozen images at ~30 ms each, so no GPU is needed.

Preprocessing and decoding follow YOLOX's own ONNX demo (0.1.1rc0+ models):
letterbox to 416x416 with grey (114) padding, raw BGR 0-255 (no normalising).
The model's output per anchor is [dx, dy, log w, log h, objectness, 80 classes]:
objectness and classes are already sigmoided, the box is not decoded, so we
redo YOLOX's `demo_postprocess` grid/stride maths here.

Why boxes matter: "is there a car in the frame" is always yes when the truck is
parked in the driveway. The motion gate (`moving`) keeps only objects that sit in
the part of the picture that changed since the camera's reference frame.
"""

import logging
from dataclasses import dataclass
from functools import cached_property
from io import BytesIO
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter

log = logging.getLogger(__name__)

INPUT = 416
STRIDES = (8, 16, 32)  # YOLOX heads: 52x52, 26x26 and 13x13 grids at 416

# COCO class ids grouped into the three labels the report uses.
GROUPS: dict[str, set[int]] = {
	"person": {0},
	"vehicle": {1, 2, 3, 5, 7},  # bicycle, car, motorcycle, bus, truck
	"animal": {14, 15, 16, 17, 18, 19, 21},  # bird, cat, dog, horse, sheep, cow, bear
}

# Motion mask is built at this width: plenty for "did this region change",
# and the diff stays well under a millisecond.
MASK_WIDTH = 320


@dataclass(frozen=True)
class Box:
	"""One detection in original-image pixels (x1, y1) top-left, (x2, y2) bottom-right."""

	label: str
	score: float
	x1: float
	y1: float
	x2: float
	y2: float

	@property
	def area(self) -> float:
		return max(0.0, self.x2 - self.x1) * max(0.0, self.y2 - self.y1)


@dataclass
class Reference:
	"""A camera's quiet frame: what 'nothing happening' looks like right now."""

	img: Image.Image
	boxes: list[Box]  # what was already there (the parked truck)
	ts: float  # epoch seconds taken


# ---------- pure helpers (tested directly) ----------


def letterbox(img: Image.Image) -> tuple[np.ndarray, float]:
	"""Resize keeping aspect ratio, pad bottom/right with 114. Returns (1x3xHxW, scale)."""
	rgb = img.convert("RGB")
	scale = min(INPUT / rgb.width, INPUT / rgb.height)
	small = rgb.resize((int(rgb.width * scale), int(rgb.height * scale)), Image.BILINEAR)
	canvas = np.full((INPUT, INPUT, 3), 114, dtype=np.uint8)
	canvas[: small.height, : small.width] = np.asarray(small)
	bgr = canvas[:, :, ::-1]  # YOLOX was trained on BGR (OpenCV) images
	return np.ascontiguousarray(bgr.transpose(2, 0, 1)[None], dtype=np.float32), scale


def grids(size: int = INPUT) -> tuple[np.ndarray, np.ndarray]:
	"""Per-anchor (x, y) grid cell and stride, in the model's output order.

	Same layout as YOLOX's demo_postprocess: each stride's grid row by row
	(meshgrid of x then y), strides concatenated small to large.
	"""
	cells, strides = [], []
	for s in STRIDES:
		n = size // s
		xv, yv = np.meshgrid(np.arange(n), np.arange(n))
		cells.append(np.stack((xv, yv), 2).reshape(-1, 2))
		strides.append(np.full((n * n, 1), s))
	return np.concatenate(cells).astype(np.float32), np.concatenate(strides).astype(np.float32)


def decode(raw: np.ndarray, scale: float, thresholds: dict[str, float]) -> list[Box]:
	"""Raw (N, 85) output -> boxes above each label's threshold, in original pixels."""
	cells, strides = grids()
	xy = (raw[:, :2] + cells) * strides  # box centre, letterboxed pixels
	wh = np.exp(raw[:, 2:4]) * strides
	x1y1 = (xy - wh / 2) / scale  # undo the letterbox resize (padding is bottom/right only)
	x2y2 = (xy + wh / 2) / scale
	scores = raw[:, 4:5] * raw[:, 5:]  # objectness x class probability
	boxes: list[Box] = []
	for label, ids in GROUPS.items():
		thr = thresholds.get(label)
		if thr is None:  # label switched off
			continue
		best = scores[:, sorted(ids)].max(axis=1)
		for i in np.flatnonzero(best >= thr):
			x1, y1 = (float(v) for v in x1y1[i])
			x2, y2 = (float(v) for v in x2y2[i])
			boxes.append(Box(label, round(float(best[i]), 2), x1, y1, x2, y2))
	return nms(boxes)


def iou(a: Box, b: Box) -> float:
	ix = max(0.0, min(a.x2, b.x2) - max(a.x1, b.x1))
	iy = max(0.0, min(a.y2, b.y2) - max(a.y1, b.y1))
	inter = ix * iy
	union = a.area + b.area - inter
	return inter / union if union > 0 else 0.0


def nms(boxes: list[Box], limit: float = 0.5) -> list[Box]:
	"""Neighbouring anchors fire on the same object; keep the best of each cluster."""
	kept: list[Box] = []
	for b in sorted(boxes, key=lambda b: b.score, reverse=True):
		if all(k.label != b.label or iou(k, b) < limit for k in kept):
			kept.append(b)
	return kept


def _grey(img: Image.Image) -> np.ndarray:
	"""Small, blurred, brightness-normalised greyscale, so auto-exposure isn't 'motion'."""
	g = img.convert("L")
	g = g.resize((MASK_WIDTH, max(1, round(g.height * MASK_WIDTH / g.width))), Image.BILINEAR)
	a = np.asarray(g.filter(ImageFilter.GaussianBlur(2)), dtype=np.float32)
	return a - a.mean()


def change_mask(ref: Image.Image, cur: Image.Image, diff: int = 25) -> np.ndarray:
	"""Boolean mask (MASK_WIDTH wide) of where `cur` differs from `ref`."""
	a, b = _grey(ref), _grey(cur.resize(ref.size) if cur.size != ref.size else cur)
	mask = np.abs(a - b) > diff
	# Grow the changed blobs a little so an object's edges count as part of it.
	img = Image.fromarray(mask.astype(np.uint8) * 255).filter(ImageFilter.MaxFilter(5))
	return np.asarray(img) > 0


def overlap(box: Box, mask: np.ndarray, width: int, height: int) -> float:
	"""Share of the box (0-1) that falls on changed pixels. width/height: image size."""
	mh, mw = mask.shape
	x1, x2 = (int(np.clip(v * mw / width, 0, mw)) for v in (box.x1, box.x2))
	y1, y2 = (int(np.clip(v * mh / height, 0, mh)) for v in (box.y1, box.y2))
	if x2 <= x1 or y2 <= y1:
		return 0.0
	return float(mask[y1:y2, x1:x2].mean())


def moving(
	boxes: list[Box],
	size: tuple[int, int],
	mask: np.ndarray | None,
	ref_boxes: list[Box],
	*,
	min_overlap: float = 0.35,
	whole_frame: float = 0.6,
	same_place: float = 0.6,
) -> list[Box]:
	"""The boxes that moved since the reference frame.

	* No reference yet (mask None): nothing to compare, so every box counts (the
	  old behaviour) rather than silently hiding a real person.
	* Most of the frame changed (headlights sweep, IR day/night switch): the pixel
	  diff says nothing, so fall back to position: a box sitting where the same kind
	  of object sat in the reference frame (IoU >= same_place) is parked.
	* Otherwise: keep a box only if at least min_overlap of it changed.
	"""
	if mask is None:
		return list(boxes)
	if mask.mean() >= whole_frame:
		return [
			b
			for b in boxes
			if not any(r.label == b.label and iou(r, b) >= same_place for r in ref_boxes)
		]
	return [b for b in boxes if overlap(b, mask, *size) >= min_overlap]


def best_labels(boxes: list[Box]) -> dict[str, float]:
	"""{label: best confidence}: what the store and the report already speak."""
	out: dict[str, float] = {}
	for b in boxes:
		out[b.label] = max(out.get(b.label, 0.0), b.score)
	return out


# ---------- the model ----------


class Detector:
	def __init__(
		self,
		model_path: Path,
		threshold: float = 0.45,
		per_label: dict[str, float] | None = None,
	):
		self.model_path = model_path
		self.threshold = threshold
		# Labels missing here use `threshold`; per_label lets person run stricter.
		self.thresholds = {label: threshold for label in GROUPS} | (per_label or {})

	@cached_property
	def session(self):
		import onnxruntime as ort  # lazy: only loaded when a pending photo exists

		opts = ort.SessionOptions()
		opts.intra_op_num_threads = 2  # be a polite neighbour to other services on the host
		return ort.InferenceSession(str(self.model_path), opts, providers=["CPUExecutionProvider"])

	def boxes(self, img: Image.Image) -> list[Box]:
		"""Every person/vehicle/animal above its threshold, in original pixels."""
		tensor, scale = letterbox(img)
		raw = self.session.run(None, {"images": tensor})[0][0]  # (3549, 85)
		return decode(raw, scale, self.thresholds)

	def reference(self, jpg: bytes, ts: float) -> Reference:
		"""Turn a quiet snapshot into a reference frame (image + what's parked in it)."""
		img = Image.open(BytesIO(jpg)).convert("RGB")
		return Reference(img, self.boxes(img), ts)

	def check(
		self,
		jpg: bytes,
		ref: Reference | None,
		*,
		min_overlap: float = 0.35,
		whole_frame: float = 0.6,
	) -> dict[str, float]:
		"""{label: best confidence} for objects that moved since `ref` (all of them if None)."""
		img = Image.open(BytesIO(jpg)).convert("RGB")
		boxes = self.boxes(img)
		mask = change_mask(ref.img, img) if ref else None
		kept = moving(
			boxes,
			img.size,
			mask,
			ref.boxes if ref else [],
			min_overlap=min_overlap,
			whole_frame=whole_frame,
		)
		return best_labels(kept)

	def labels(self, jpg: bytes) -> dict[str, float]:
		"""{label: best confidence}, with no motion gate (used when there's no reference)."""
		return best_labels(self.boxes(Image.open(BytesIO(jpg))))
