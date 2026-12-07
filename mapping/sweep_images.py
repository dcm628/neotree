"""
Keeps every camera frame a mapping sweep reads, so the sweep can be
re-processed later with a better detector, different thresholds, a dim-level
centroid, per-colour-channel centroids, etc. - without re-running it (the
tree gets decorated, and the LEDs move, after a mapping session).

Layout, one folder per sweep:
    sweep_images/sweep_0021/
        manifest.json                 settings, cameras (serials), levels, stations
        A_top/  A_bottom/  B_top/  B_bottom/
            tree_off.png  tree_dim.png             one each per sweep
            led0123_bg.png                         all LEDs off, just before this LED
            led0123_L255_a1s0.png                  lit at level 255: attempt 1, sample 0
            led0123_L255_a1s1.png                  ...the averaging samples
            led0123_L032_s0.png                    the same LED re-lit at level 32

Frames are written exactly as the pipeline saw them (the camera's MJPEG,
decoded by OpenCV), as lossless PNG. PNG encoding takes ~60 ms a frame on the
Pi 4, so it runs on worker threads (OpenCV releases the GIL) and never delays
the sweep's own capture timing. If the disk gets low, saving stops with a
warning; the sweep itself carries on.
"""
import json
import os
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import cv2

DEFAULT_IMAGE_ROOT = "sweep_images"
MIN_FREE_BYTES = 3 * 1024 ** 3


class FrameSaver:
    def __init__(self, root, sweep_id, workers=3, max_pending=240):
        self.dir = os.path.join(root, f"sweep_{sweep_id:04d}")
        os.makedirs(self.dir, exist_ok=True)
        self.pool = ThreadPoolExecutor(max_workers=workers)
        self.slots = threading.BoundedSemaphore(max_pending)
        self.lock = threading.Lock()
        self.saved = 0
        self.bytes = 0
        self.failed = 0
        self.stopped = False
        self.made_dirs = set()

    def _check_space(self):
        free = shutil.disk_usage(self.dir).free
        if free < MIN_FREE_BYTES and not self.stopped:
            self.stopped = True
            print(f"\n*** WARNING: only {free / 1e9:.1f} GB free - STOPPED saving sweep images "
                  f"(the sweep continues; centroids still go to the DB) ***\n")

    def _write(self, path, frame):
        try:
            ok, buf = cv2.imencode(".png", frame, [cv2.IMWRITE_PNG_COMPRESSION, 1])
            if not ok:
                raise RuntimeError("imencode failed")
            with open(path, "wb") as f:
                f.write(buf.tobytes())
            with self.lock:
                self.saved += 1
                self.bytes += len(buf)
                if self.saved % 500 == 0:
                    self._check_space()
        except Exception as e:  # never let a save error kill the sweep
            with self.lock:
                self.failed += 1
                if self.failed <= 5:
                    print(f"WARNING: could not save {path}: {e}")
        finally:
            self.slots.release()

    def save(self, camera, name, frame):
        """camera e.g. 'A_top'; name e.g. 'led0123_bg'. Non-blocking unless
        the writers fall far behind (then it waits rather than eat RAM)."""
        if frame is None or self.stopped:
            return
        d = os.path.join(self.dir, camera)
        if d not in self.made_dirs:
            os.makedirs(d, exist_ok=True)
            self.made_dirs.add(d)
        self.slots.acquire()
        self.pool.submit(self._write, os.path.join(d, name + ".png"), frame.copy())

    def write_manifest(self, manifest):
        with open(os.path.join(self.dir, "manifest.json"), "w") as f:
            json.dump(manifest, f, indent=2, default=str)

    def close(self):
        t0 = time.time()
        self.pool.shutdown(wait=True)
        print(f"Sweep images: {self.saved} frames, {self.bytes / 1e9:.2f} GB in {self.dir}"
              f"{f', {self.failed} FAILED' if self.failed else ''}"
              f" (flushed in {time.time() - t0:.1f}s)")


class NullSaver:
    dir = None

    def save(self, camera, name, frame):
        pass

    def write_manifest(self, manifest):
        pass

    def close(self):
        pass
