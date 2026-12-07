"""
Live camera previews on the Pi's monitors for the mapping session
(mapping_session.py, capture_calibration_images.py --preview).

The cameras are mounted portrait (raw image +x is world up, +y the camera's
right), so every view is rotated to show up as up. Shown side by side in the
order given, e.g. A top, A bottom, B top, B bottom.
"""
import os

os.environ.setdefault("DISPLAY", ":0")

import cv2

WINDOW = "NeoTree cameras"
SCALE = 0.45


def upright(frame):
    return cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)


def to_view(x, y, raw_width):
    """A raw-image point in the upright, scaled view."""
    return int(y * SCALE), int((raw_width - 1 - x) * SCALE)


def tile(frames, labels, decorate=None):
    """frames: raw BGR frames (None allowed). decorate(i, view, raw_width) may
    draw on each scaled upright view. Returns the side-by-side image."""
    views = []
    for i, (frame, label) in enumerate(zip(frames, labels)):
        if frame is None:
            view = None
            raw_w = 1280
        else:
            raw_w = frame.shape[1]
            view = cv2.resize(upright(frame), None, fx=SCALE, fy=SCALE, interpolation=cv2.INTER_AREA)
            # Display only: brighten a dim room so it's still usable for aiming.
            import numpy as np
            p99 = float(np.percentile(view, 99))
            if p99 < 200:
                view = cv2.convertScaleAbs(view, alpha=min(8.0, 220.0 / max(p99, 1.0)))
        if view is None:
            import numpy as np
            view = np.zeros((int(1280 * SCALE), int(720 * SCALE), 3), np.uint8)
        if decorate:
            decorate(i, view, raw_w)
        cv2.rectangle(view, (0, 0), (view.shape[1], 26), (0, 0, 0), -1)
        cv2.putText(view, label, (6, 19), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 1, cv2.LINE_AA)
        views.append(view)
    return cv2.hconcat(views)


def show(image, banner=None):
    if banner:
        pad = cv2.copyMakeBorder(image, 0, 34, 0, 0, cv2.BORDER_CONSTANT, value=(30, 30, 30))
        cv2.putText(pad, banner, (8, pad.shape[0] - 11), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1,
                    cv2.LINE_AA)
        image = pad
    cv2.imshow(WINDOW, image)
    return cv2.waitKey(1) & 0xFF


def close():
    cv2.destroyAllWindows()
    for _ in range(5):
        cv2.waitKey(1)


def crosshair(i, view, raw_w):
    h, w = view.shape[:2]
    cv2.line(view, (w // 2, 0), (w // 2, h), (0, 255, 255), 1)
    cv2.line(view, (0, h // 2), (w, h // 2), (0, 255, 255), 1)
    cv2.circle(view, (w // 2, h // 2), 12, (0, 255, 255), 1)
