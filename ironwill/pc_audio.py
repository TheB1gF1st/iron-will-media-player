"""Visualize whatever the PC is playing (Spotify, a browser, a game...).

How it works: Windows "loopback" capture (WASAPI) hears everything going to the default speakers.
We serve that sound as a plain stream on 127.0.0.1 and the silent VisualizerPlayer reads it like a file,
so every existing visualizer works unchanged. Read-only: we never play or change the PC's audio.
Uses PyAudioWPatch (MIT license, permissive, safe for the paid version)."""
import queue
import socket
import threading
import time

RATE, CHANNELS = 48000, 2
CHUNK_S = 0.02                       # 20 ms packets
SILENCE = bytes(int(RATE * CHUNK_S) * CHANNELS * 4)


class PcAudioStream:
    def __init__(self):
        self.url = ""
        self._stop = threading.Event()
        self._q = queue.Queue(maxsize=50)
        self._pa = self._stream = self._srv = None
        self.rate, self.channels = RATE, CHANNELS
        self.device = ""

    def start(self):
        import pyaudiowpatch as pa
        self._pa = pa.PyAudio()
        dev = self._pa.get_default_wasapi_loopback()
        self.device = dev["name"].replace(" [Loopback]", "")
        self.rate = int(dev["defaultSampleRate"])
        self.channels = max(1, min(2, int(dev["maxInputChannels"])))

        def cb(data, frames, info, status):
            try: self._q.put_nowait(data)
            except queue.Full: pass             # visualizer fell behind: drop, never lag
            return (None, pa.paContinue)

        self._stream = self._pa.open(format=pa.paFloat32, channels=self.channels, rate=self.rate, input=True,
                                     input_device_index=dev["index"], frames_per_buffer=int(self.rate * CHUNK_S),
                                     stream_callback=cb)
        self._srv = socket.socket(); self._srv.bind(("127.0.0.1", 0)); self._srv.listen(1)
        self.url = f"tcp://127.0.0.1:{self._srv.getsockname()[1]}"
        threading.Thread(target=self._serve, daemon=True).start()
        return self

    def _serve(self):
        silence = bytes(int(self.rate * CHUNK_S) * self.channels * 4)
        while not self._stop.is_set():
            self._srv.settimeout(0.5)
            try: conn, _ = self._srv.accept()
            except OSError: continue
            with conn:
                # Tiny socket buffer: audio waiting in Windows' send queue is audio the picture is late for.
                try: conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, int(self.rate * CHUNK_S) * self.channels * 4 * 2)
                except OSError: pass
                nxt = time.monotonic()
                while not self._stop.is_set():
                    # If the visualizer fell behind, skip the backlog and send the newest audio: stay on the beat.
                    while self._q.qsize() > 2:
                        try: self._q.get_nowait()
                        except queue.Empty: break
                    try: data = self._q.get(timeout=CHUNK_S)
                    except queue.Empty: data = silence   # Windows sends nothing during silence: keep the picture moving
                    try: conn.sendall(data)
                    except OSError: break                 # visualizer closed or switched styles: wait for it to reconnect
                    nxt += CHUNK_S
                    time.sleep(max(0.0, nxt - time.monotonic()) if data is silence else 0)

    def mpv_options(self):
        return {"demuxer": "rawaudio", "demuxer-rawaudio-format": "floatle",
                "demuxer-rawaudio-channels": str(self.channels), "demuxer-rawaudio-rate": str(self.rate),
                "cache": "no", "demuxer-readahead-secs": "0",
                # Live music, silent player: draw each frame the moment it's made instead of waiting on the
                # (null) audio output's ~0.2 s buffer, so the picture lands on the beat.
                "audio-buffer": "0", "video-latency-hacks": "yes",
                # A style too heavy for the CPU drops frames instead of falling behind and racing to catch up.
                "framedrop": "decoder+vo", "video-sync": "audio"}

    def stop(self):
        self._stop.set()
        for close in (lambda: self._stream.stop_stream(), lambda: self._stream.close(),
                      lambda: self._pa.terminate(), lambda: self._srv.close()):
            try: close()
            except Exception: pass
