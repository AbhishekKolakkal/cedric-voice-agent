"""Offline tests for the CRM video pipeline (app/voice/video.py): no browser, no LiveKit."""
import base64
import io
import sys
import threading
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.voice.video import LatestFrame, VideoPublisher, decode_jpeg  # noqa: E402


def jpeg_b64(w=64, h=40, color=(200, 10, 10)):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG")
    return base64.b64encode(buf.getvalue()).decode()


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def test_latest_frame_keeps_only_newest_and_counts_drops():
    slot = LatestFrame()
    slot.put("a", 1.0)
    slot.put("b", 2.0)            # "a" was never taken: dropped
    slot.put("c", 3.0)            # "b" dropped
    assert slot.take() == ("c", 3.0)
    assert slot.take() is None
    assert slot.received == 3 and slot.dropped == 2


def test_decode_resizes_to_track_size():
    rgba = decode_jpeg(jpeg_b64(64, 40), 32, 20)
    assert len(rgba) == 32 * 20 * 4
    assert abs(rgba[0] - 200) < 20 and rgba[3] == 255


def test_publisher_publishes_new_frames_and_repeats_last():
    slot, clock, published = LatestFrame(), Clock(), []
    pub = VideoPublisher(slot, lambda rgba, cap: published.append((len(rgba), cap)),
                         width=32, height=20, fps=10, stats_interval_s=1000, clock=clock)
    pub.tick()                                    # nothing captured yet: nothing to publish
    assert published == []
    slot.put(jpeg_b64(), 99.5)
    pub.tick()                                    # new frame
    pub.tick()                                    # no new frame: repeat the last one
    assert published == [(32 * 20 * 4, 99.5), (32 * 20 * 4, 0.0)]


def test_stats_window():
    slot, clock, stats = LatestFrame(), Clock(), []
    pub = VideoPublisher(slot, lambda rgba, cap: None, width=32, height=20, fps=10,
                         stats_interval_s=5, on_stats=stats.append, clock=clock)
    for i in range(50):                           # 5 s at 10 fps; a new frame every other tick
        if i % 2 == 0:
            slot.put(jpeg_b64(), clock.t)
            slot.put(jpeg_b64(), clock.t)         # a second frame in the same tick: one dropped
        pub.record_latency(clock.t - 0.02, clock.t)
        clock.t += 0.1
        pub.tick()
    (s,) = stats
    assert s["window_s"] == 5.0
    assert s["published_fps"] == 10.0 and s["new_frame_fps"] == 5.0
    assert s["captured_fps"] == 10.0 and s["dropped"] == 25
    assert s["chrome_to_publish_ms"]["avg"] == 20.0
    assert s["chrome_to_python_ms"] is not None and "bursty_arrivals" in s
    assert s["decode_ms_avg"] is not None


def test_publisher_thread_decodes_off_the_caller_thread():
    slot, published, threads = LatestFrame(), threading.Event(), []

    def publish(rgba, cap):
        threads.append(threading.current_thread().name)
        published.set()

    pub = VideoPublisher(slot, publish, width=32, height=20, fps=50, stats_interval_s=1000)
    pub.start()
    slot.put(jpeg_b64(), 1.0)
    assert published.wait(2)
    pub.stop()
    assert threads[0] == "video-publisher"


def test_new_frames_are_published_promptly_and_repeats_use_keepalive_rate():
    import time
    slot, times = LatestFrame(), []
    pub = VideoPublisher(slot, lambda frame, cap: times.append((time.time(), cap)), width=32, height=20,
                         fps=12, keepalive_fps=4, stats_interval_s=1000)
    pub.start()
    time.sleep(0.2)
    t_put = time.time()
    slot.put(jpeg_b64(), t_put)
    time.sleep(1.05)
    pub.stop()
    new = [t for t, cap in times if cap]
    repeats = [t for t, cap in times if not cap]
    assert new and new[0] - t_put < 0.06                 # not held until a fixed 83 ms tick
    assert 3 <= len(repeats) <= 5                         # ~4 per second, not 12


def test_new_frames_are_capped_at_fps():
    import time
    slot, new = LatestFrame(), []
    pub = VideoPublisher(slot, lambda frame, cap: new.append(cap) if cap else None, width=32, height=20,
                         fps=10, keepalive_fps=0, stats_interval_s=1000)
    pub.start()
    end = time.time() + 1.0
    while time.time() < end:                              # Chrome sending ~100 fps
        slot.put(jpeg_b64(), time.time())
        time.sleep(0.01)
    pub.stop()
    assert 8 <= len(new) <= 12 and slot.dropped > 50     # published ~10/s, the rest dropped
