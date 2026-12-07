"""Motion gate: only objects in the part of the picture that changed count.

Pure-function tests run everywhere; the end-to-end one needs the shipped model
(Docker image, or YOLOX_MODEL pointing at a download) and skips otherwise.
"""

import os
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw

from cybernet.overnight.detect import INPUT, Box, decode, grids, moving, nms, overlap

W, H = 640, 360


def scene(person_at: int | None = None) -> Image.Image:
	"""Dark yard with a parked 'truck' (bright block); optionally a 'person' at x."""
	img = Image.new("RGB", (W, H), (25, 25, 30))
	d = ImageDraw.Draw(img)
	d.rectangle((60, 200, 260, 300), fill=(160, 160, 160))  # parked truck: never moves
	if person_at is not None:
		d.rectangle((person_at, 120, person_at + 40, 300), fill=(220, 220, 220))
	return img


TRUCK = Box("vehicle", 0.8, 60, 200, 260, 300)


def person(x: int) -> Box:
	return Box("person", 0.8, x, 120, x + 40, 300)


def test_grid_layout_matches_yolox():
	cells, strides = grids()
	assert len(cells) == (INPUT // 8) ** 2 + (INPUT // 16) ** 2 + (INPUT // 32) ** 2 == 3549
	# Row-major within the first head: index 1 is x=1, y=0; index 52 starts row y=1.
	assert cells[1].tolist() == [1, 0] and cells[52].tolist() == [0, 1]
	assert strides[0, 0] == 8 and strides[-1, 0] == 32


def test_decode_one_anchor_into_original_pixels():
	raw = np.zeros((3549, 85), dtype=np.float32)
	i = 5 * 52 + 10  # stride-8 head, cell x=10, y=5
	raw[i, :4] = [0.5, 0.5, np.log(4), np.log(4)]  # centre mid-cell, 32 px square
	raw[i, 4], raw[i, 5 + 2] = 0.9, 0.9  # objectness, class 2 = car
	(b,) = decode(raw, scale=0.5, thresholds={"vehicle": 0.45})
	assert b.label == "vehicle" and b.score == 0.81
	# Centre (10.5*8, 5.5*8) = (84, 44) letterboxed, so (168, 88) at scale 0.5; 64 px wide.
	assert [round(v) for v in (b.x1, b.y1, b.x2, b.y2)] == [136, 56, 200, 120]


def test_per_label_threshold_and_off():
	raw = np.zeros((3549, 85), dtype=np.float32)
	raw[0, 4], raw[0, 5] = 0.8, 0.8  # a 0.64 "person"
	assert decode(raw, 1.0, {"person": 0.45})
	assert not decode(raw, 1.0, {"person": 0.7})  # stricter person threshold
	assert not decode(raw, 1.0, {})  # label switched off


def test_nms_keeps_the_best_of_a_cluster():
	a, b = Box("person", 0.9, 0, 0, 10, 10), Box("person", 0.7, 1, 1, 11, 11)
	assert nms([b, a]) == [a]
	assert len(nms([a, Box("animal", 0.7, 1, 1, 11, 11)])) == 2  # other labels don't suppress


def test_parked_truck_is_ignored_and_walking_person_kept():
	from cybernet.overnight.detect import change_mask

	mask = change_mask(scene(), scene(person_at=400))
	kept = moving([TRUCK, person(400)], (W, H), mask, [TRUCK])
	assert [b.label for b in kept] == ["person"]
	assert overlap(TRUCK, mask, W, H) < 0.05


def test_no_reference_keeps_everything():
	assert moving([TRUCK], (W, H), None, []) == [TRUCK]


def test_whole_frame_change_falls_back_to_position():
	everything = np.ones((180, 320), dtype=bool)  # headlights / IR switch
	kept = moving([TRUCK, person(400)], (W, H), everything, [TRUCK])
	assert [b.label for b in kept] == ["person"]  # truck sat there before: parked


def test_brightness_shift_alone_is_not_motion():
	from cybernet.overnight.detect import change_mask

	brighter = Image.eval(scene(), lambda v: min(255, v + 40))  # auto-exposure step
	assert change_mask(scene(), brighter).mean() < 0.05


def test_real_model_ignores_parked_vehicle():
	"""YOLOX's own dog.jpg: dog, bicycle, truck. Paint the dog out for the reference."""
	from cybernet.overnight.detect import Detector, change_mask

	model = Path(os.environ.get("YOLOX_MODEL", "/opt/models/yolox_nano.onnx"))
	photo = Path(os.environ.get("YOLOX_DOG", "/opt/models/dog.jpg"))
	if not (model.is_file() and photo.is_file()):
		pytest.skip("model or sample photo not installed")
	cur = Image.open(photo).convert("RGB")
	det = Detector(model)
	boxes = det.boxes(cur)
	assert {b.label for b in boxes} == {"animal", "vehicle"}
	dog = next(b for b in boxes if b.label == "animal")
	ref = cur.copy()
	ref.paste((110, 110, 110), tuple(round(v) for v in (dog.x1, dog.y1, dog.x2, dog.y2)))
	kept = moving(boxes, cur.size, change_mask(ref, cur), det.boxes(ref))
	assert [b.label for b in kept] == ["animal"]
