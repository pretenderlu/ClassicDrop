"""Zero-dependency cross-platform audio playback and synced video preview for music, podcasts and videos."""

import ctypes
from pathlib import Path
from queue import Empty, Full, Queue
import signal
import subprocess
import tempfile
from threading import Event, Thread
import time
import tkinter as tk
from tkinter import messagebox, ttk
import uuid
import wave

from imageio_ffmpeg import get_ffmpeg_exe
from PIL import Image, ImageTk

from cover_dialog import _fit_toplevel
import diagnostics
import system
import theme
import video_convert as vc
from i18n import tr


def format_clock(seconds):
    total = max(0, int(round(seconds or 0)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def format_size(size_bytes):
    size = max(0, int(size_bytes or 0))
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    return f"{max(1, round(size / 1024))} KB"


def decode_audio_wav(source, dest_wav, *, start_s=0.0, duration_s=None, cancelled=None):
    """Decode any audio/video/CUE slice into a clean 44.1 kHz 16-bit stereo PCM WAV for instant local playback."""
    source = Path(source).resolve(strict=True)
    args = [get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
    if start_s and start_s > 0:
        args.extend(["-ss", f"{start_s:.3f}"])
    args.extend(["-i", str(source), "-vn", "-sn", "-dn"])
    if duration_s and duration_s > 0:
        args.extend(["-t", f"{duration_s:.3f}"])
    args.extend(["-acodec", "pcm_s16le", "-ar", "44100", "-ac", "2", str(dest_wav)])
    with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.PIPE, **system.NO_WINDOW) as proc:
        while proc.poll() is None:
            if cancelled and cancelled():
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        pass
                return False
            time.sleep(0.03)
        if proc.returncode:
            detail = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", "replace").strip()[-400:]
            raise ValueError(tr("无法解码音频用于试听。\n{detail}", detail=detail))
    return Path(dest_wav).is_file() and Path(dest_wav).stat().st_size > 44


class AudioPlayer:
    """Main-thread-safe local audio player backed by Windows winmm MCI or macOS afplay."""

    def __init__(self):
        self._alias = f"cd_{uuid.uuid4().hex[:10]}"
        self._winmm = None
        if system.WINDOWS:
            try:
                self._winmm = ctypes.WinDLL("winmm")
                self._winmm.mciSendStringW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_void_p]
                self._winmm.mciSendStringW.restype = ctypes.c_uint
            except OSError:
                self._winmm = None
        self._wav_path = None
        self._temp_dir = None
        self._state = "stopped"  # stopped | playing | paused
        self._duration_ms = 0
        self._mac_proc = None
        self._mac_base_ms = 0
        self._mac_started = 0.0
        self._mac_paused_ms = 0

    def _mci(self, cmd):
        if self._winmm is None:
            return 1, ""
        buf = ctypes.create_unicode_buffer(256)
        err = self._winmm.mciSendStringW(cmd, buf, 256, None)
        return err, buf.value

    def load_wav(self, wav_path, *, duration_ms=0, start_ms=0, autoplay=True):
        self.stop(keep_temp=True)
        self._wav_path = Path(wav_path)
        if system.WINDOWS and self._winmm is not None:
            err, _ = self._mci(f'open "{self._wav_path}" type waveaudio alias {self._alias}')
            if err:
                raise OSError(tr("无法打开音频播放设备（MCI {err}）。", err=err))
            self._mci(f"set {self._alias} time format milliseconds")
            err, raw_len = self._mci(f"status {self._alias} length")
            self._duration_ms = int(raw_len) if not err and raw_len.isdigit() else int(duration_ms or 0)
            pos = max(0, min(int(start_ms), max(0, self._duration_ms - 50)))
            if autoplay:
                self._mci(f"play {self._alias} from {pos}")
                self._state = "playing"
            else:
                self._mci(f"seek {self._alias} to {pos}")
                self._state = "paused"
            return
        # macOS (afplay) / fallback
        wav_ms = 0
        try:
            with wave.open(str(self._wav_path), "rb") as wf:
                rate = wf.getframerate()
                if rate > 0:
                    wav_ms = int(round(wf.getnframes() * 1000.0 / rate))
        except Exception:
            wav_ms = 0
        self._duration_ms = wav_ms or int(duration_ms or 0)
        self._mac_base_ms = max(0, int(start_ms))
        self._mac_paused_ms = self._mac_base_ms
        if autoplay:
            self._start_mac(self._mac_base_ms)
        else:
            self._state = "paused"

    def _start_mac(self, offset_ms):
        self._kill_mac()
        if not system.MAC or self._wav_path is None or not self._wav_path.is_file():
            self._state = "playing"
            self._mac_base_ms = offset_ms
            self._mac_started = time.monotonic()
            return
        play_path = self._wav_path
        if offset_ms > 200:
            # Slice with FFmpeg for clean seek on afplay.
            sliced = self._wav_path.with_name(f"seek_{uuid.uuid4().hex[:6]}.wav")
            try:
                decode_audio_wav(self._wav_path, sliced, start_s=offset_ms / 1000.0)
                play_path = sliced
            except Exception:
                play_path = self._wav_path
        try:
            self._mac_proc = subprocess.Popen(["/usr/bin/afplay", str(play_path)],
                                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                              stderr=subprocess.DEVNULL)
        except OSError:
            self._mac_proc = None
        self._mac_base_ms = offset_ms
        self._mac_started = time.monotonic()
        self._state = "playing"

    def _kill_mac(self):
        if self._mac_proc is not None:
            try:
                if hasattr(signal, "SIGCONT"):
                    self._mac_proc.send_signal(signal.SIGCONT)
            except OSError:
                pass
            try:
                self._mac_proc.terminate()
                self._mac_proc.wait(timeout=1)
            except Exception:
                try:
                    self._mac_proc.kill()
                except Exception:
                    pass
            self._mac_proc = None

    @property
    def state(self):
        if system.WINDOWS and self._winmm is not None and self._state != "stopped":
            err, mode = self._mci(f"status {self._alias} mode")
            if err or mode == "stopped":
                self._state = "stopped"
            elif mode == "paused":
                self._state = "paused"
            elif mode == "playing":
                self._state = "playing"
        elif not system.WINDOWS and self._state == "playing":
            if self._mac_proc is not None and self._mac_proc.poll() is not None:
                self._state = "stopped"
            elif self._duration_ms > 0 and self.position_ms >= self._duration_ms:
                self._state = "stopped"
        return self._state

    @property
    def duration_ms(self):
        return self._duration_ms

    @property
    def position_ms(self):
        if system.WINDOWS and self._winmm is not None:
            if self._state == "stopped":
                return 0
            err, raw = self._mci(f"status {self._alias} position")
            return int(raw) if not err and raw.isdigit() else 0
        if self._state == "playing":
            pos = self._mac_base_ms + int((time.monotonic() - self._mac_started) * 1000)
            return min(pos, self._duration_ms) if self._duration_ms else pos
        if self._state == "paused":
            return self._mac_paused_ms
        return 0

    def pause(self):
        if self.state != "playing":
            return
        if system.WINDOWS and self._winmm is not None:
            self._mci(f"pause {self._alias}")
            self._state = "paused"
        else:
            self._mac_paused_ms = self.position_ms
            if self._mac_proc is not None and hasattr(signal, "SIGSTOP"):
                try:
                    self._mac_proc.send_signal(signal.SIGSTOP)
                except OSError:
                    pass
            self._state = "paused"

    def resume(self):
        if self.state != "paused":
            return
        if system.WINDOWS and self._winmm is not None:
            self._mci(f"resume {self._alias}")
            self._state = "playing"
        else:
            if self._mac_proc is not None and self._mac_proc.poll() is None and hasattr(signal, "SIGCONT"):
                try:
                    self._mac_proc.send_signal(signal.SIGCONT)
                    self._mac_base_ms = self._mac_paused_ms
                    self._mac_started = time.monotonic()
                    self._state = "playing"
                    return
                except OSError:
                    pass
            self._start_mac(self._mac_paused_ms)

    def seek(self, ms):
        if self._wav_path is None:
            return
        pos = max(0, min(int(ms), max(0, self._duration_ms - 50)))
        was_playing = self.state == "playing"
        if system.WINDOWS and self._winmm is not None:
            if was_playing:
                self._mci(f"play {self._alias} from {pos}")
                self._state = "playing"
            else:
                self._mci(f"seek {self._alias} to {pos}")
                self._state = "paused"
        else:
            self._mac_paused_ms = pos
            if was_playing:
                self._start_mac(pos)
            else:
                self._kill_mac()
                self._state = "paused"

    def stop(self, *, keep_temp=False):
        if system.WINDOWS and self._winmm is not None:
            self._mci(f"stop {self._alias}")
            self._mci(f"close {self._alias}")
        self._kill_mac()
        self._state = "stopped"
        if not keep_temp:
            self._wav_path = None
            self._duration_ms = 0
            if self._temp_dir is not None:
                try:
                    self._temp_dir.cleanup()
                except OSError:
                    pass
                self._temp_dir = None

    def set_temp_dir(self, temp_dir):
        if self._temp_dir is not None and self._temp_dir is not temp_dir:
            try:
                self._temp_dir.cleanup()
            except OSError:
                pass
        self._temp_dir = temp_dir


AUDITION_CHUNK_S = 240.0  # four minutes of the 44.1 kHz stereo WAV is about 42 MB


def _wav_seconds(path):
    try:
        with wave.open(str(path), "rb") as wav:
            return wav.getnframes() / wav.getframerate() if wav.getframerate() else 0.0
    except (OSError, EOFError, wave.Error):
        return 0.0


class ChunkedPlayback:
    """Plays a long source through an AudioPlayer a few minutes at a time.

    Decoding a whole one-hour podcast before the first sound meant a long wait and over 600 MB of WAV on disk.
    Here the first chunk plays as soon as it is decoded, the following one is decoded in the background while
    this one plays, and a seek outside what is decoded starts again from there.

    The span is start_s for duration_s seconds of the file, or the rest of it. Positions are milliseconds from
    the start of the span. Every method runs on the interface thread; tick() has to be called from its timer.
    """

    def __init__(self, player, source, *, start_s=0.0, duration_s=None, duration_ms=0, chunk_s=AUDITION_CHUNK_S):
        self.player = player
        self.source = Path(source)
        self.base_s = max(0.0, float(start_s or 0.0))
        self.limit_s = float(duration_s) if duration_s else None
        self.total_ms = int(self.limit_s * 1000) if self.limit_s else int(duration_ms or 0)
        self.chunk_s = float(chunk_s)
        self.error = None
        self.finished = False
        self._dir = tempfile.TemporaryDirectory(prefix="ClassicDrop-play-")
        player.set_temp_dir(self._dir)  # the player removes it when it stops for good
        self._serial = 0
        self._loaded = None  # (offset_s, wav_path, length_s, last) of the chunk in the player
        self._job = None  # the decode whose chunk is loaded as soon as it is ready
        self._next = None  # the following chunk, decoded ahead
        self._hold = False  # paused while waiting for a chunk

    def _decode(self, offset_s):
        self._serial += 1
        job = {"offset": offset_s, "path": Path(self._dir.name) / f"chunk-{self._serial}.wav",
               "cancel": Event(), "done": Event(), "length": 0.0, "total": None, "error": None}
        want = self.chunk_s
        if self.limit_s is not None:
            want = min(want, max(0.05, self.limit_s - offset_s))
        probe = self.total_ms <= 0 and self.limit_s is None

        def work():
            try:
                if probe:
                    try:
                        from audio_convert import source_audio
                        job["total"] = float(source_audio(self.source).info.length)
                    except Exception:  # only the slider's range depends on it
                        job["total"] = None
                ok = decode_audio_wav(self.source, job["path"], start_s=self.base_s + offset_s, duration_s=want,
                                      cancelled=job["cancel"].is_set)
                if ok:
                    job["length"] = _wav_seconds(job["path"])
                job["want"] = want
            except Exception as exc:
                job["error"] = diagnostics.friendly_error(exc)
            finally:
                job["done"].set()

        job["thread"] = Thread(target=work, daemon=True)
        job["thread"].start()
        return job

    def _drop(self, job):
        if job is not None:
            job["cancel"].set()

    def start(self, at_ms=0, *, autoplay=True):
        """Play from at_ms, decoding from there."""
        self._drop(self._job)
        self._drop(self._next)
        self._next = None
        self.finished = False
        self.error = None
        self._hold = not autoplay
        if self._loaded is not None:
            self.player.stop(keep_temp=True)
            self._loaded = None
        self._job = self._decode(max(0, at_ms) / 1000.0)

    @property
    def state(self):
        """loading, playing, paused, ended or error."""
        if self.error:
            return "error"
        if self.finished:
            return "ended"
        if self._job is not None or self._loaded is None:
            return "loading"
        st = self.player.state
        return "loading" if st == "stopped" else st

    @property
    def ready(self):
        """Whether any sound has been decoded yet."""
        return self._loaded is not None or self.finished

    @property
    def position_ms(self):
        if self.finished:
            return self.duration_ms
        if self._job is not None:
            return int(self._job["offset"] * 1000)
        if self._loaded is not None:
            return int(self._loaded[0] * 1000) + self.player.position_ms
        return 0

    @property
    def duration_ms(self):
        return self.total_ms

    @property
    def wants_pause(self):
        """Whether the listener paused: what a chunk that is still decoding will do once it is ready."""
        return self._hold

    def pause(self):
        self._hold = True
        if self.state == "playing":
            self.player.pause()

    def resume(self):
        self._hold = False
        if self.state == "paused":
            self.player.resume()

    def seek(self, ms):
        ms = max(0, int(ms))
        if self.total_ms:
            ms = min(ms, max(0, self.total_ms - 50))
        loaded = self._loaded
        if (loaded is not None and self._job is None and not self.finished
                and loaded[0] * 1000 <= ms < (loaded[0] + loaded[2]) * 1000 - 200):
            self.player.seek(ms - int(loaded[0] * 1000))
            return
        self.start(ms, autoplay=self.finished or not self._hold)

    def tick(self):
        job = self._job
        if job is not None and job["done"].is_set():
            self._job = None
            if job["cancel"].is_set():
                return
            if job["total"] and not self.total_ms:
                self.total_ms = int(job["total"] * 1000)
            if job["error"] or job["length"] <= 0:
                self.error = job["error"] or tr("无法解码音频用于试听。")
                return
            last = job["length"] < job.get("want", self.chunk_s) - 0.25
            if self.total_ms:
                last = last or job["offset"] + job["length"] >= self.total_ms / 1000 - 0.25
            if last and not self.total_ms:
                self.total_ms = int((job["offset"] + job["length"]) * 1000)
            try:
                self.player.load_wav(job["path"], duration_ms=int(job["length"] * 1000), autoplay=not self._hold)
            except Exception as exc:
                self.error = str(exc)
                return
            if self._loaded is not None and self._loaded[1] != job["path"]:
                self._loaded[1].unlink(missing_ok=True)
            self._loaded = (job["offset"], job["path"], job["length"], last)
            return
        loaded = self._loaded
        if loaded is None or self._job is not None or self.finished:
            return
        st = self.player.state
        if st == "stopped":
            if loaded[3]:
                self.finished = True
            elif self._next is not None:
                self._job, self._next = self._next, None
            else:
                self._job = self._decode(loaded[0] + loaded[2])
        elif st == "playing" and not loaded[3] and self._next is None and \
                self.player.position_ms >= loaded[2] * 500:
            self._next = self._decode(loaded[0] + loaded[2])

    def close(self):
        """Stop and let go of every decoder, so that nothing holds the source file afterwards."""
        for job in (self._job, self._next):
            if job is not None:
                job["cancel"].set()
                job["thread"].join(timeout=2)
        self._job = self._next = self._loaded = None
        self.player.stop()


class VideoFrameStreamer:
    """Streams screen-sized RGB frames from FFmpeg starting at a given timestamp for smooth Tk preview playback."""

    def __init__(self, source, width, height, *, start_s=0.0, fps=15, framing=None):
        self.source = Path(source).resolve(strict=True)
        self.width = width
        self.height = height
        self.start_s = max(0.0, float(start_s))
        self.fps = fps
        self.framing = vc.normalize_video_framing(framing)
        self.frame_bytes = width * height * 3
        self.frames = Queue(maxsize=8)
        self.stopped = Event()
        self.eof = Event()
        self._proc = None
        self._thread = Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        vf = ",".join(vc.build_video_filter_chain(
            None, self.framing, width=self.width, height=self.height, fps=self.fps,
        ))
        args = [get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error"]
        if self.start_s > 0:
            args.extend(["-ss", f"{self.start_s:.3f}"])
        args.extend(["-i", str(self.source), "-map", "0:v:0", "-vf", vf,
                     "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"])
        try:
            self._proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                          stderr=subprocess.DEVNULL, **system.NO_WINDOW)
            idx = 0
            while not self.stopped.is_set():
                raw = self._read_exact(self._proc.stdout, self.frame_bytes)
                if len(raw) < self.frame_bytes:
                    break
                ts = self.start_s + idx / self.fps
                idx += 1
                img = Image.frombytes("RGB", (self.width, self.height), raw)
                while not self.stopped.is_set():
                    try:
                        self.frames.put((ts, img), timeout=0.08)
                        break
                    except Full:
                        continue
        except Exception as exc:
            diagnostics.log.info("视频预览解码结束：%s", exc)
        finally:
            self.eof.set()
            self._terminate()
            proc = self._proc
            if proc is not None and proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass

    @staticmethod
    def _read_exact(stream, size):
        buf = bytearray()
        while len(buf) < size:
            chunk = stream.read(size - len(buf))
            if not chunk:
                break
            buf.extend(chunk)
        return bytes(buf)

    def _terminate(self):
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def close(self):
        self.stopped.set()
        self._terminate()
        while True:
            try:
                self.frames.get_nowait()
            except Empty:
                break


class VideoPreviewDialog(tk.Toplevel):
    """Modal iPod-screen video preview player with framing editor, in-dialog transcoding and output verification."""

    def __init__(self, parent, *, path, title="", profile=None, subtitle_path=None,
                 subtitle_font=vc.DEFAULT_SUBTITLE_FONT, subtitle_size=vc.DEFAULT_SUBTITLE_SIZE,
                 framing=None, preconverted=None, initial_pos=0.0,
                 on_apply=None, on_set_cover=None, start_view="screen"):
        super().__init__(parent)
        self.withdraw()
        self.editable = on_apply is not None or on_set_cover is not None
        self.on_apply = on_apply
        self.on_set_cover = on_set_cover
        prefix = tr("视频构图与预转码") if self.editable else tr("视频试看")
        self.title(f"{prefix} · {title or Path(path).name}")
        self.px = theme.scaler(parent)
        self.previous_grab = parent.grab_current()
        if parent.winfo_viewable():
            self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", self.close)

        self.path = Path(path).resolve(strict=True)
        self.profile = profile or vc.CLASSIC_VIDEO
        self.subtitle_path = Path(subtitle_path).resolve() if (subtitle_path and Path(subtitle_path).is_file()) else None
        self.subtitle_font = subtitle_font
        self.subtitle_size = subtitle_size
        self.framing = vc.normalize_video_framing(framing)
        self.preconverted = preconverted if (preconverted is not None and preconverted.path.is_file()) else None
        self._initial_preconverted = self.preconverted
        self._owned_temp_files = set()
        if self.preconverted is not None and start_view != "crop":
            self.view_mode = "output"
        elif self.editable and start_view == "crop":
            self.view_mode = "crop"
        else:
            self.view_mode = "screen"
        self.cues = ()
        if self.subtitle_path is not None:
            try:
                self.cues = vc.parse_srt(self.subtitle_path)
            except Exception:
                self.cues = ()

        try:
            self.vinfo = vc.probe_video(self.path)
        except Exception:
            self.vinfo = None
        self.duration = self.vinfo.duration if self.vinfo else 0.0
        self.has_audio = self.vinfo.has_audio if self.vinfo else False
        self.screen_w = self.profile.screen_width
        self.screen_h = self.profile.screen_height
        # Scale up on desktop for comfortable viewing while preserving exact iPod screen aspect ratio.
        scale_up = 1.5 if self.screen_w <= 360 else 1.35
        self.disp_w = self.px(round(self.screen_w * scale_up))
        self.disp_h = self.px(round(self.screen_h * scale_up))
        self.stage_w = max(self.disp_w, self.px(710)) if self.editable else self.disp_w
        self.stage_h = self.disp_h

        self.audio = AudioPlayer()
        self.streamer = None
        self.playing = False
        self.dragging = False
        self.play_start_wall = 0.0
        self.play_start_pos = 0.0
        start_pos = max(0.0, min(float(initial_pos or 0.0), max(0.0, self.duration - 0.1))) if self.duration > 0 else 0.0
        self.current_pos = start_pos
        self._audio_temp_dir = None
        self._source_wav = None
        self._output_wav = None
        self._output_wav_for = None
        self.wav_ready = None
        self.autoplay_on_audio = (self.view_mode != "crop")
        self.decode_cancel = Event()
        self._audio_gen = 0
        self._audio_job = None  # (file being decoded, its own cancel event, thread)
        self.transcoding = False
        self._transcode_cancel = Event()
        self._transcode_gen = 0
        self.pending_frame = None
        self.photo = None
        self._source_frame = None
        self._source_frame_ts = None
        self._crop_meta = None
        self._pan_drag = None
        self._trim_gen = 0
        self._trim_busy = False
        self._syncing_zoom = False
        self.timer = None
        self.messages = Queue()

        self._layout()
        self.bind("<Escape>", lambda _: self.close())
        self.bind("<space>", lambda _: self.toggle_play())
        extra_h = self.px(252 if self.editable else 124)
        extra_w = self.px(48)
        _fit_toplevel(self, parent, self.stage_w + extra_w, self.stage_h + extra_h,
                      self.stage_w + self.px(36), self.stage_h + extra_h - self.px(12))
        self.deiconify()
        self.grab_set()
        theme.title_bar(self)
        self.pos_var.set(self.current_pos)
        self.time_lbl.configure(text=f"{format_clock(self.current_pos)} / {format_clock(self.duration)}")
        self._sync_toolbar()
        self._load_static_frame(self.current_pos)
        self.timer = self.after(30, self._tick)
        self._prepare_audio()

    def _layout(self):
        px = self.px
        self.configure(bg=theme.SURFACE)
        self.columnconfigure(0, weight=1)
        stage_row = 2 if self.editable else 0
        self.rowconfigure(stage_row, weight=1)

        if self.editable:
            bar = tk.Frame(self, bg=theme.BAR, padx=px(14), pady=px(8))
            bar.grid(row=0, sticky="ew")
            bar.columnconfigure(0, weight=1)

            row1 = tk.Frame(bar, bg=theme.BAR)
            row1.grid(row=0, sticky="ew")
            self.view_screen_btn = ttk.Button(row1, text=tr("实机模拟"), command=lambda: self.set_view_mode("screen"))
            self.view_screen_btn.pack(side="left", padx=px(0, 4))
            self.view_crop_btn = ttk.Button(row1, text=tr("原片取景框"), command=lambda: self.set_view_mode("crop"))
            self.view_crop_btn.pack(side="left", padx=px(0, 4))
            self.view_output_btn = ttk.Button(row1, text=tr("成片验收"), command=lambda: self.set_view_mode("output"))
            self.view_output_btn.pack(side="left", padx=px(0, 12))

            self.fit_btn = ttk.Button(row1, text=tr("完整留黑边"), command=lambda: self.set_fit_mode("fit"))
            self.fit_btn.pack(side="left", padx=px(0, 4))
            self.fill_btn = ttk.Button(row1, text=tr("裁切铺满"), command=lambda: self.set_fit_mode("fill"))
            self.fill_btn.pack(side="left", padx=px(0, 10))

            self.auto_trim_btn = ttk.Button(row1, text=tr("自动去黑边"), command=self.toggle_auto_trim)
            self.auto_trim_btn.pack(side="left", padx=px(0, 4))
            self.reset_btn = ttk.Button(row1, text=tr("重置"), width=5, command=self.reset_framing)
            self.reset_btn.pack(side="right")

            row2 = tk.Frame(bar, bg=theme.BAR)
            row2.grid(row=1, sticky="ew", pady=px(6, 0))
            row2.columnconfigure(3, weight=1)
            self.rot_left_btn = ttk.Button(row2, text=tr("↺ 左转"), width=6, command=lambda: self.rotate_by(-90))
            self.rot_left_btn.grid(row=0, column=0, padx=px(0, 4))
            self.rot_right_btn = ttk.Button(row2, text=tr("↻ 右转"), width=6, command=lambda: self.rotate_by(90))
            self.rot_right_btn.grid(row=0, column=1, padx=px(0, 12))
            tk.Label(row2, text=tr("缩放"), bg=theme.BAR, fg=theme.MUTED, font=(theme.FONT, 9)).grid(
                row=0, column=2, padx=px(0, 6))
            self.zoom_var = tk.DoubleVar(self, self.framing.zoom)
            self.zoom_scale = ttk.Scale(
                row2, from_=vc.MIN_VIDEO_ZOOM, to=vc.MAX_VIDEO_ZOOM,
                variable=self.zoom_var, orient="horizontal", command=self._on_zoom_slide,
                style="Bar.Horizontal.TScale",
            )
            self.zoom_scale.grid(row=0, column=3, sticky="ew")
            self.zoom_lbl = tk.Label(row2, text="100%", width=5, bg=theme.BAR, fg=theme.NAVY, font=(theme.FONT, 9))
            self.zoom_lbl.grid(row=0, column=4, padx=px(6, 6))
            self.center_btn = ttk.Button(row2, text=tr("居中"), width=5, command=self.center_pan)
            self.center_btn.grid(row=0, column=5, padx=px(0, 8))
            if self.on_set_cover is not None:
                self.cover_btn = ttk.Button(row2, text=tr("设为封面"), command=self.capture_as_cover)
                self.cover_btn.grid(row=0, column=6)
            else:
                self.cover_btn = None

            # Green banner shown whenever a freshly transcoded output M4V is ready for verification.
            self.ready_banner = tk.Frame(self, bg=theme.OK_FILL, padx=px(14), pady=px(6))
            self.ready_banner.grid(row=1, sticky="ew")
            self.ready_banner.columnconfigure(0, weight=1)
            self.ready_lbl = tk.Label(self.ready_banner, text="", bg=theme.OK_FILL, fg=theme.OK_TEXT,
                                      anchor="w", font=(theme.FONT, 9, "bold"))
            self.ready_lbl.grid(row=0, column=0, sticky="ew")
            self.back_edit_btn = ttk.Button(self.ready_banner, text=tr("继续调整构图"),
                                            command=lambda: self.set_view_mode("crop"))
            self.back_edit_btn.grid(row=0, column=1, padx=px(8, 0))
            self.ready_banner.grid_remove()
        else:
            self.ready_banner = None

        stage = tk.Frame(self, bg=theme.FLOW, padx=px(14), pady=px(10))
        stage.grid(row=stage_row, sticky="nsew")
        self.canvas = tk.Canvas(stage, width=self.stage_w, height=self.stage_h, bg="#0e1014", bd=0,
                                highlightthickness=1, highlightbackground=theme.LINE)
        self.canvas.pack()
        if self.editable:
            self.canvas.bind("<ButtonPress-1>", self._pan_start)
            self.canvas.bind("<B1-Motion>", self._pan_move)
            self.canvas.bind("<ButtonRelease-1>", self._pan_end)
            self.canvas.bind("<MouseWheel>", self._on_wheel)
            self.canvas.bind("<Button-4>", lambda e: self._step_zoom(0.06))
            self.canvas.bind("<Button-5>", lambda e: self._step_zoom(-0.06))

        # Dedicated in-dialog transcoding progress strip (hidden until user starts pre-transcoding).
        self.transcode_bar = tk.Frame(self, bg=theme.SIDE, padx=px(14), pady=px(8))
        self.transcode_bar.grid(row=stage_row + 1, sticky="ew")
        self.transcode_bar.columnconfigure(0, weight=1)
        self.transcode_lbl = tk.Label(self.transcode_bar, text=tr("正在准备转码…"), bg=theme.SIDE, fg=theme.NAVY,
                                      anchor="w", font=(theme.FONT, 9))
        self.transcode_lbl.grid(row=0, column=0, sticky="ew", padx=px(0, 10))
        self.transcode_cancel_btn = ttk.Button(self.transcode_bar, text=tr("取消转码"), command=self.cancel_transcode)
        self.transcode_cancel_btn.grid(row=0, column=1, rowspan=2, sticky="e")
        self.transcode_prog = ttk.Progressbar(self.transcode_bar, mode="determinate", maximum=100)
        self.transcode_prog.grid(row=1, column=0, sticky="ew", padx=px(0, 10), pady=px(5, 0))
        self.transcode_bar.grid_remove()

        ctrl = tk.Frame(self, bg=theme.BAR, padx=px(14), pady=px(10))
        ctrl.grid(row=stage_row + 2, sticky="ew")
        ctrl.columnconfigure(1, weight=1)
        self.play_btn = ttk.Button(ctrl, text=tr("▶ 播放"), width=8, command=self.toggle_play)
        self.play_btn.grid(row=0, column=0, padx=px(0, 10))
        self.pos_var = tk.DoubleVar(self, 0.0)
        self.slider = ttk.Scale(ctrl, from_=0.0, to=max(0.1, self.duration), variable=self.pos_var,
                                orient="horizontal", command=self._on_slide, style="Bar.Horizontal.TScale")
        self.slider.grid(row=0, column=1, sticky="ew")
        self.slider.bind("<ButtonPress-1>", self._drag_start)
        self.slider.bind("<ButtonRelease-1>", self._drag_end)
        self.time_lbl = tk.Label(ctrl, text=f"0:00 / {format_clock(self.duration)}", bg=theme.BAR,
                                 fg=theme.MUTED, font=(theme.FONT, 9))
        self.time_lbl.grid(row=0, column=2, padx=px(10, 0))

        foot = tk.Frame(ctrl, bg=theme.BAR)
        foot.grid(row=1, column=0, columnspan=3, sticky="ew", pady=px(7, 0))
        foot.columnconfigure(0, weight=1)
        self.status_lbl = tk.Label(foot, text=self._default_status(), bg=theme.BAR, fg=theme.MUTED,
                                   anchor="w", font=(theme.FONT, 8))
        self.status_lbl.grid(row=0, column=0, sticky="ew", padx=px(0, 8))
        if self.on_apply is not None:
            btns = tk.Frame(foot, bg=theme.BAR)
            btns.grid(row=0, column=1, sticky="e")
            ttk.Button(btns, text=tr("取消"), command=self.close).pack(side="left", padx=px(0, 6))
            self.save_only_btn = ttk.Button(btns, text=tr("仅保存构图"), command=self._on_secondary_action)
            self.save_only_btn.pack(side="left", padx=px(0, 6))
            self.primary_btn = ttk.Button(btns, text=tr("开始转码成片"), style="Accent.TButton",
                                          command=self._on_primary_action)
            self.primary_btn.pack(side="left")
            # Alias for tests/callers inspecting the primary action button.
            self.apply_btn = self.primary_btn
        else:
            self.save_only_btn = self.primary_btn = self.apply_btn = None

    def _active_media_path(self):
        if self.view_mode == "output" and self.preconverted is not None and self.preconverted.path.is_file():
            return self.preconverted.path
        return self.path

    def _active_wav(self):
        if self.view_mode == "output" and self.preconverted is not None and self._output_wav_for == self.preconverted.path:
            return self._output_wav
        return self._source_wav

    def _default_status(self):
        if self.view_mode == "output" and self.preconverted is not None:
            pre = self.preconverted
            sub_note = tr(" · 含烧录字幕") if pre.has_subtitles else ""
            return tr("实机成片 · {width}×{height} M4V · {value}{sub_note}", width=pre.width, height=pre.height, value=format_size(pre.size_bytes), sub_note=sub_note)
        base = f"{self.screen_w}×{self.screen_h} · {self.framing.summary()}"
        if self.subtitle_path is not None:
            base += tr(" · 含外挂字幕")
        if self.editable:
            return base + tr(" · 拖动移焦点 / 滚轮缩放")
        return tr("iPod 屏幕 ") + base

    def _sync_toolbar(self):
        if not self.editable:
            return
        busy = self.transcoding
        has_out = self.preconverted is not None and self.preconverted.path.is_file()
        self.view_screen_btn.configure(
            style="Accent.TButton" if self.view_mode == "screen" else "TButton",
            state="disabled" if busy else "normal",
        )
        self.view_crop_btn.configure(
            style="Accent.TButton" if self.view_mode == "crop" else "TButton",
            state="disabled" if busy else "normal",
        )
        self.view_output_btn.configure(
            style="Accent.TButton" if self.view_mode == "output" else "TButton",
            state="normal" if (has_out and not busy) else "disabled",
        )
        self.fit_btn.configure(
            style="Accent.TButton" if self.framing.fit == "fit" else "TButton",
            state="disabled" if busy else "normal",
        )
        self.fill_btn.configure(
            style="Accent.TButton" if self.framing.fit == "fill" else "TButton",
            state="disabled" if busy else "normal",
        )
        if not self._trim_busy:
            self.auto_trim_btn.configure(
                text=tr("清除黑边") if self.framing.trim is not None else tr("自动去黑边"),
                state="disabled" if busy else "normal",
            )
        self.rot_left_btn.configure(state="disabled" if busy else "normal")
        self.rot_right_btn.configure(state="disabled" if busy else "normal")
        self.zoom_scale.configure(state="disabled" if busy else "normal")
        self._syncing_zoom = True
        try:
            self.zoom_var.set(self.framing.zoom)
        finally:
            self._syncing_zoom = False
        self.zoom_lbl.configure(text=f"{round(self.framing.zoom * 100)}%")
        self.center_btn.configure(
            state="normal" if (not busy and (self.framing.pan_x != 0.0 or self.framing.pan_y != 0.0)) else "disabled",
        )
        self.reset_btn.configure(state="normal" if (not busy and not self.framing.is_default) else "disabled")
        if self.cover_btn is not None:
            self.cover_btn.configure(state="disabled" if busy else "normal")
        self.play_btn.configure(state="disabled" if busy else "normal")
        self.slider.configure(state="disabled" if busy else "normal")

        if self.ready_banner is not None:
            if has_out and not busy:
                pre = self.preconverted
                sub_note = tr(" · 含烧录字幕") if pre.has_subtitles else ""
                self.ready_lbl.configure(
                    text=tr("✓ 实机成片已就绪 · {width}×{height} M4V · {value}{sub_note} · 验收无误后请点「确认用于导入」", width=pre.width, height=pre.height, value=format_size(pre.size_bytes), sub_note=sub_note),
                )
                self.ready_banner.grid()
            else:
                self.ready_banner.grid_remove()

        if self.primary_btn is not None and self.save_only_btn is not None:
            if busy:
                self.save_only_btn.configure(text=tr("仅保存构图"), state="disabled")
                self.primary_btn.configure(text=tr("正在转码…"), state="disabled")
            elif has_out:
                self.save_only_btn.configure(text=tr("重新转码"), state="normal")
                self.primary_btn.configure(text=tr("确认用于导入"), state="normal")
            else:
                self.save_only_btn.configure(text=tr("仅保存构图"), state="normal")
                self.primary_btn.configure(text=tr("开始转码成片"), state="normal")

    def _invalidate_preconverted(self):
        old = self.preconverted
        if old is None:
            return
        self.preconverted = None
        if old.path in self._owned_temp_files:
            # Windows will not delete a file that is still being read. Two things may be reading this one: the
            # frame stream while the finished video plays, and the decode of its sound track, which starts the
            # moment transcoding ends.
            if self.view_mode == "output":
                self._stop_stream()
            job = self._audio_job
            if job is not None and job[0] == old.path:
                job[1].set()
                job[2].join(timeout=2)
                self._audio_job = None
            try:
                old.path.unlink(missing_ok=True)
                self._owned_temp_files.discard(old.path)
            except OSError:
                pass  # still in use: it stays on the list that close() clears
        if self._output_wav_for == old.path:
            self._output_wav = None
            self._output_wav_for = None
        if self.view_mode == "output":
            self.view_mode = "screen"

    def _update_framing(self, new_framing, *, status_msg=None):
        if self.transcoding:
            return
        norm = vc.normalize_video_framing(new_framing)
        if norm == self.framing and status_msg is None:
            return
        if norm != self.framing:
            self._invalidate_preconverted()
        self.framing = norm
        self._sync_toolbar()
        if status_msg:
            self.status_lbl.configure(text=status_msg)
        else:
            self.status_lbl.configure(text=self._default_status())
        if self.playing:
            self.start_playback(self._clock_seconds())
        else:
            self._render_static()

    def set_view_mode(self, mode):
        if not self.editable or self.transcoding or mode not in ("screen", "crop", "output") or mode == self.view_mode:
            return
        if mode == "output" and (self.preconverted is None or not self.preconverted.path.is_file()):
            return
        was_playing = self.playing
        pos = self._clock_seconds() if was_playing else self.current_pos
        if mode == "crop" and was_playing:
            self.pause_playback()
        elif was_playing:
            self.pause_playback()
        self.view_mode = mode
        self._sync_toolbar()
        self.status_lbl.configure(text=self._default_status())
        if mode == "output":
            self._load_static_frame(pos)
            if was_playing:
                self.start_playback(pos)
        else:
            self._ensure_source_frame(pos)
            self._render_static()
            if was_playing and mode == "screen":
                self.start_playback(pos)

    def set_fit_mode(self, fit):
        if fit not in vc.VIDEO_FIT_MODES or self.transcoding:
            return
        self._update_framing(vc.VideoFraming(
            fit=fit, zoom=self.framing.zoom, pan_x=self.framing.pan_x, pan_y=self.framing.pan_y,
            rotate=self.framing.rotate, trim=self.framing.trim,
        ))

    def rotate_by(self, delta_deg):
        if self.transcoding:
            return
        new_rot = (self.framing.rotate + delta_deg) % 360
        # Rotation swaps/flips orientation, so reset trim and pan to avoid mismatched coordinates.
        self._update_framing(vc.VideoFraming(
            fit=self.framing.fit, zoom=self.framing.zoom, pan_x=0.0, pan_y=0.0,
            rotate=new_rot, trim=None,
        ))

    def center_pan(self):
        if self.transcoding:
            return
        self._update_framing(vc.VideoFraming(
            fit=self.framing.fit, zoom=self.framing.zoom, pan_x=0.0, pan_y=0.0,
            rotate=self.framing.rotate, trim=self.framing.trim,
        ))

    def reset_framing(self):
        if self.transcoding:
            return
        self._update_framing(vc.DEFAULT_VIDEO_FRAMING, status_msg=tr("已重置为默认画面设置。"))

    def _on_zoom_slide(self, value):
        if self._syncing_zoom or self.transcoding:
            return
        z = round(max(vc.MIN_VIDEO_ZOOM, min(vc.MAX_VIDEO_ZOOM, float(value))), 2)
        if abs(z - self.framing.zoom) < 0.005:
            return
        if self.playing:
            self.pause_playback()
        self._ensure_source_frame(self.current_pos)
        self._update_framing(vc.VideoFraming(
            fit=self.framing.fit, zoom=z, pan_x=self.framing.pan_x, pan_y=self.framing.pan_y,
            rotate=self.framing.rotate, trim=self.framing.trim,
        ))

    def _step_zoom(self, delta):
        if not self.editable or self.transcoding:
            return
        z = round(max(vc.MIN_VIDEO_ZOOM, min(vc.MAX_VIDEO_ZOOM, self.framing.zoom + delta)), 2)
        if abs(z - self.framing.zoom) < 0.005:
            return
        if self.playing:
            self.pause_playback()
        self._ensure_source_frame(self.current_pos)
        self._update_framing(vc.VideoFraming(
            fit=self.framing.fit, zoom=z, pan_x=self.framing.pan_x, pan_y=self.framing.pan_y,
            rotate=self.framing.rotate, trim=self.framing.trim,
        ))

    def _on_wheel(self, event):
        if self.view_mode == "output":
            return
        step = 0.06 if event.delta > 0 else -0.06
        self._step_zoom(step)

    def toggle_auto_trim(self):
        if self._trim_busy or self.transcoding:
            return
        if self.framing.trim is not None:
            self._update_framing(vc.VideoFraming(
                fit=self.framing.fit, zoom=self.framing.zoom, pan_x=0.0, pan_y=0.0,
                rotate=self.framing.rotate, trim=None,
            ), status_msg=tr("已恢复原始边缘。"))
            return
        self._trim_busy = True
        self._trim_gen += 1
        gen = self._trim_gen
        rot = self.framing.rotate
        self.auto_trim_btn.configure(text=tr("检测中…"), state="disabled")
        self.status_lbl.configure(text=tr("正在采样检测视频自带黑边…"))
        path, dur, msgs, cancel = self.path, self.duration, self.messages, self.decode_cancel

        def worker():
            try:
                trim = vc.detect_video_black_bars(path, rotate=rot, duration=dur)
                if not cancel.is_set():
                    msgs.put(("trim_done", (gen, rot, trim)))
            except Exception:
                if not cancel.is_set():
                    msgs.put(("trim_done", (gen, rot, None)))

        Thread(target=worker, daemon=True).start()

    def capture_as_cover(self):
        if self.on_set_cover is None or self.transcoding:
            return
        ts = self._clock_seconds() if self.playing else self.current_pos
        try:
            src = self._source_frame if (self._source_frame is not None and self._source_frame_ts is not None
                                         and abs(self._source_frame_ts - ts) < 0.08) else vc.extract_source_frame(self.path, ts)
            jpeg = vc.render_framed_cover_jpeg(src, self.profile, self.framing)
        except Exception as exc:
            self.status_lbl.configure(text=tr("截取封面失败：{exc}", exc=exc))
            return
        self.on_set_cover(jpeg, ts)
        self.status_lbl.configure(text=tr("已将 {value} 画面设为视频封面。", value=format_clock(ts)))

    def _on_primary_action(self):
        if self.transcoding:
            return
        if self.preconverted is not None and self.preconverted.path.is_file():
            self.confirm_apply(keep_preconverted=True)
        else:
            self.start_transcode()

    def _on_secondary_action(self):
        if self.transcoding:
            return
        if self.preconverted is not None and self.preconverted.path.is_file():
            self.start_transcode()
        else:
            self.confirm_apply(keep_preconverted=False)

    def start_transcode(self):
        if not self.editable or self.transcoding:
            return
        if self.playing:
            self.pause_playback()
        self._invalidate_preconverted()
        self.transcoding = True
        self._transcode_cancel = Event()
        self._transcode_gen += 1
        gen = self._transcode_gen
        self.transcode_prog["value"] = 0
        self.transcode_lbl.configure(text=tr("正在初始化视频编码器，请稍候…"))
        self.transcode_cancel_btn.configure(state="normal", text=tr("取消转码"))
        self.transcode_bar.grid()
        self._sync_toolbar()
        self.status_lbl.configure(text=tr("正在预览窗口内转码生成 iPod 实机成片…"))

        src, profile, framing = self.path, self.profile, self.framing
        sub_path, sub_font, sub_size = self.subtitle_path, self.subtitle_font, self.subtitle_size
        cancel_evt, msgs, dlg_cancel = self._transcode_cancel, self.messages, self.decode_cancel

        def on_prog(info):
            if not cancel_evt.is_set() and not dlg_cancel.is_set():
                msgs.put(("transcode_progress", (gen, info)))

        def worker():
            try:
                pre = vc.preconvert_video(
                    src, profile, subtitle_path=sub_path,
                    subtitle_font=sub_font, subtitle_size=sub_size,
                    framing=framing, progress=on_prog,
                    cancelled=lambda: cancel_evt.is_set() or dlg_cancel.is_set(),
                )
                if not cancel_evt.is_set() and not dlg_cancel.is_set():
                    msgs.put(("transcode_done", (gen, pre)))
                else:
                    try:
                        pre.path.unlink(missing_ok=True)
                    except OSError:
                        pass
            except vc.VideoTranscodeCancelled:
                if not dlg_cancel.is_set():
                    msgs.put(("transcode_cancelled", gen))
            except Exception as exc:
                if not dlg_cancel.is_set():
                    msgs.put(("transcode_error", (gen, diagnostics.friendly_error(exc))))

        Thread(target=worker, daemon=True).start()

    def cancel_transcode(self):
        if not self.transcoding:
            return
        self._transcode_cancel.set()
        self.transcode_cancel_btn.configure(state="disabled", text=tr("正在取消…"))
        self.transcode_lbl.configure(text=tr("正在中止转码并清理半成品…"))

    def confirm_apply(self, *, keep_preconverted=True):
        chosen_framing = self.framing
        chosen_pre = self.preconverted if (keep_preconverted and self.preconverted is not None and self.preconverted.path.is_file()) else None
        if chosen_pre is not None:
            # Transfer ownership to caller so close() will NOT delete it.
            self._owned_temp_files.discard(chosen_pre.path)
        callback = self.on_apply
        self.close()
        if callback is not None:
            callback(chosen_framing, chosen_pre)

    def apply_framing(self):
        self.confirm_apply(keep_preconverted=(self.preconverted is not None))

    def _ensure_source_frame(self, ts):
        if self._source_frame is not None and self._source_frame_ts is not None and abs(self._source_frame_ts - ts) < 0.05:
            return self._source_frame
        try:
            self._source_frame = vc.extract_source_frame(self.path, ts)
            self._source_frame_ts = ts
        except Exception:
            self._source_frame = None
            self._source_frame_ts = None
        return self._source_frame

    def _pan_start(self, event):
        if not self.editable or self.transcoding or self.view_mode == "output":
            return
        if self.playing:
            self.pause_playback()
        src = self._ensure_source_frame(self.current_pos)
        if src is None:
            return
        rot = vc.rotate_pil_image(src, self.framing.rotate)
        geom = vc.compute_framing_geometry(rot.width, rot.height, self.screen_w, self.screen_h, self.framing)
        slack_x, slack_y = geom["slack"]
        if slack_x < 1.0 and slack_y < 1.0:
            return
        self._pan_drag = (event.x, event.y, self.framing.pan_x, self.framing.pan_y, geom)

    def _pan_move(self, event):
        if not self._pan_drag:
            return
        sx, sy, base_px, base_py, geom = self._pan_drag
        dx = event.x - sx
        dy = event.y - sy
        slack_x, slack_y = geom["slack"]
        new_px, new_py = base_px, base_py
        if self.view_mode == "crop" and self._crop_meta:
            dscale = max(1e-4, self._crop_meta["disp_scale"])
            if slack_x >= 1.0:
                new_px = base_px + (dx / dscale) / (slack_x / 2.0)
            if slack_y >= 1.0:
                new_py = base_py + (dy / dscale) / (slack_y / 2.0)
        else:
            disp_scale = self.disp_w / max(1, self.screen_w)
            px_per_src = max(1e-4, geom["scale"] * disp_scale)
            if slack_x >= 1.0:
                new_px = base_px - (dx / px_per_src) / (slack_x / 2.0)
            if slack_y >= 1.0:
                new_py = base_py - (dy / px_per_src) / (slack_y / 2.0)
        self._update_framing(vc.VideoFraming(
            fit=self.framing.fit, zoom=self.framing.zoom,
            pan_x=new_px, pan_y=new_py,
            rotate=self.framing.rotate, trim=self.framing.trim,
        ))

    def _pan_end(self, _event):
        self._pan_drag = None

    def _prepare_audio(self, *, for_output=False):
        if not self.has_audio:
            if self.autoplay_on_audio:
                self.start_playback(self.current_pos)
            return
        media = self._active_media_path() if for_output else (
            self.preconverted.path if (self.view_mode == "output" and self.preconverted is not None) else self.path
        )
        is_out = bool(self.preconverted is not None and media == self.preconverted.path)
        if self._audio_temp_dir is None:
            self._audio_temp_dir = tempfile.TemporaryDirectory(prefix="ClassicDrop-play-")
            self.audio.set_temp_dir(self._audio_temp_dir)
        self._audio_gen += 1
        gen = self._audio_gen
        wav_path = Path(self._audio_temp_dir.name) / (f"out_{gen}.wav" if is_out else "src.wav")
        if self.autoplay_on_audio:
            self.status_lbl.configure(text=tr("正在准备成片音轨…") if is_out else tr("正在准备试看音轨…"))
        closing, own, msgs = self.decode_cancel, Event(), self.messages

        def cancelled():
            return closing.is_set() or own.is_set()

        def worker():
            try:
                ok = decode_audio_wav(media, wav_path, cancelled=cancelled)
                if ok and not cancelled():
                    msgs.put(("audio_ready", (gen, is_out, media, wav_path)))
            except Exception as exc:
                if not cancelled():
                    msgs.put(("audio_fail", (gen, str(exc))))

        thread = Thread(target=worker, daemon=True)
        self._audio_job = (media, own, thread)
        thread.start()

    def _render_screen_frame(self, rgb_img, ts, *, overlay_subtitles=True):
        lines = vc.active_subtitle_lines(self.cues, ts) if overlay_subtitles else ()
        composed = vc.composite_subtitle(rgb_img, lines, subtitle_font=self.subtitle_font,
                                         subtitle_size=self.subtitle_size) if lines else rgb_img
        if (composed.width, composed.height) != (self.disp_w, self.disp_h):
            resamp = Image.Resampling.BILINEAR if self.playing else Image.Resampling.LANCZOS
            composed = composed.resize((self.disp_w, self.disp_h), resamp)
        self.photo = ImageTk.PhotoImage(composed, master=self)
        self.canvas.delete("all")
        cx, cy = self.stage_w // 2, self.stage_h // 2
        self.canvas.create_image(cx, cy, image=self.photo)
        if self.stage_w > self.disp_w:
            x0, y0 = cx - self.disp_w // 2, cy - self.disp_h // 2
            self.canvas.create_rectangle(x0, y0, x0 + self.disp_w - 1, y0 + self.disp_h - 1, outline=theme.LINE)

    def _render_static(self):
        if self.view_mode == "output" and self.preconverted is not None and self.preconverted.path.is_file():
            if self.editable:
                self.canvas.configure(cursor="")
            self._crop_meta = None
            try:
                frame = vc.extract_screen_frame(self.preconverted.path, self.profile, self.current_pos,
                                                framing=vc.DEFAULT_VIDEO_FRAMING)
                self._render_screen_frame(frame, self.current_pos, overlay_subtitles=False)
            except Exception:
                pass
            return
        src = self._source_frame
        if src is None:
            try:
                frame = vc.extract_screen_frame(self.path, self.profile, self.current_pos, framing=self.framing)
                self._render_screen_frame(frame, self.current_pos, overlay_subtitles=True)
            except Exception:
                pass
            return
        rot = vc.rotate_pil_image(src, self.framing.rotate)
        geom = vc.compute_framing_geometry(rot.width, rot.height, self.screen_w, self.screen_h, self.framing)
        pannable = geom["slack"][0] >= 1.0 or geom["slack"][1] >= 1.0
        if self.editable:
            self.canvas.configure(cursor="fleur" if pannable else "")
        if self.view_mode == "crop":
            overlay, meta = vc.render_crop_overlay(
                src, self.stage_w, self.stage_h, self.screen_w, self.screen_h, self.framing,
            )
            self._crop_meta = meta
            self.photo = ImageTk.PhotoImage(overlay, master=self)
            self.canvas.delete("all")
            self.canvas.create_image(self.stage_w // 2, self.stage_h // 2, image=self.photo)
        else:
            self._crop_meta = None
            framed = vc.render_framed_image(src, self.screen_w, self.screen_h, self.framing)
            self._render_screen_frame(framed, self.current_pos, overlay_subtitles=True)

    def _load_static_frame(self, ts):
        if self.view_mode == "output" and self.preconverted is not None and self.preconverted.path.is_file():
            self._render_static()
            return
        if self.editable:
            self._ensure_source_frame(ts)
            self._render_static()
            return
        try:
            frame = vc.extract_screen_frame(self.path, self.profile, ts, framing=self.framing)
            self._render_screen_frame(frame, ts, overlay_subtitles=True)
        except Exception:
            pass

    def start_playback(self, from_s=None):
        if self.transcoding:
            return
        pos = self.current_pos if from_s is None else max(0.0, min(float(from_s), max(0.0, self.duration - 0.1)))
        if self.editable and self.view_mode == "crop":
            self.view_mode = "output" if (self.preconverted is not None and self.preconverted.path.is_file()) else "screen"
            self._sync_toolbar()
        self._stop_stream()
        self.current_pos = pos
        self.play_start_pos = pos
        self.play_start_wall = time.monotonic()
        playing_output = (self.view_mode == "output" and self.preconverted is not None and self.preconverted.path.is_file())
        media = self.preconverted.path if playing_output else self.path
        stream_framing = vc.DEFAULT_VIDEO_FRAMING if playing_output else self.framing
        self.streamer = VideoFrameStreamer(
            media, self.screen_w, self.screen_h, start_s=pos, fps=15, framing=stream_framing,
        )
        self.pending_frame = None
        wav = self._active_wav()
        self.wav_ready = wav
        if wav is not None:
            try:
                self.audio.load_wav(wav, duration_ms=int(self.duration * 1000),
                                    start_ms=int(pos * 1000), autoplay=True)
            except Exception:
                pass
        self.playing = True
        self.play_btn.configure(text=tr("⏸ 暂停"))
        self.status_lbl.configure(text=tr("正在试看 · {value}", value=self._default_status()))

    def pause_playback(self):
        if not self.playing:
            return
        self.current_pos = self._clock_seconds()
        self.playing = False
        self._stop_stream()
        self.audio.pause()
        self.play_btn.configure(text=tr("▶ 播放"))
        if self.editable:
            self._load_static_frame(self.current_pos)

    def toggle_play(self):
        if self.transcoding:
            return
        if self.playing:
            self.pause_playback()
        else:
            self.autoplay_on_audio = True
            start = 0.0 if (self.duration > 0 and self.current_pos >= self.duration - 0.25) else self.current_pos
            self.start_playback(start)

    def _clock_seconds(self):
        if self.playing and self.wav_ready is not None and self.audio.state == "playing":
            return self.audio.position_ms / 1000.0
        if self.playing:
            return self.play_start_pos + (time.monotonic() - self.play_start_wall)
        return self.current_pos

    def _drag_start(self, _):
        self.dragging = True

    def _on_slide(self, value):
        if self.dragging:
            ts = float(value)
            self.time_lbl.configure(text=f"{format_clock(ts)} / {format_clock(self.duration)}")

    def _drag_end(self, _):
        self.dragging = False
        if self.transcoding:
            return
        ts = float(self.pos_var.get())
        self.current_pos = ts
        if self.playing:
            self.start_playback(ts)
        else:
            self._load_static_frame(ts)
            self.time_lbl.configure(text=f"{format_clock(ts)} / {format_clock(self.duration)}")

    def _stop_stream(self):
        if self.streamer is not None:
            self.streamer.close()
            self.streamer = None
        self.pending_frame = None

    def _tick(self):
        self.timer = None
        if not self.winfo_exists():
            return
        try:
            while True:
                kind, data = self.messages.get_nowait()
                if kind == "audio_ready":
                    gen, is_out, media, wav_path = data
                    if is_out:
                        self._output_wav = wav_path
                        self._output_wav_for = media
                    else:
                        self._source_wav = wav_path
                    if gen == self._audio_gen and self.autoplay_on_audio and not self.transcoding:
                        self.start_playback(self.current_pos)
                elif kind == "audio_fail":
                    gen, _err = data
                    if gen == self._audio_gen and self.autoplay_on_audio and not self.transcoding:
                        self.status_lbl.configure(text=tr("音频不可用，已切换为静音试看。"))
                        self.start_playback(self.current_pos)
                elif kind == "trim_done":
                    gen, rot, trim = data
                    if gen != self._trim_gen:
                        continue
                    self._trim_busy = False
                    if rot != self.framing.rotate or self.transcoding:
                        self._sync_toolbar()
                        continue
                    if trim is None:
                        self._sync_toolbar()
                        self.status_lbl.configure(text=tr("未检测到明显片源黑边。"))
                    else:
                        self._update_framing(vc.VideoFraming(
                            fit=self.framing.fit, zoom=self.framing.zoom, pan_x=0.0, pan_y=0.0,
                            rotate=self.framing.rotate, trim=trim,
                        ), status_msg=tr("已自动去除片源自带黑边。"))
                elif kind == "transcode_progress":
                    gen, info = data
                    if gen != self._transcode_gen or not self.transcoding:
                        continue
                    pct = info["pct"]
                    self.transcode_prog["value"] = pct
                    parts = [tr("正在转码实机成片 {pct}%", pct=pct)]
                    if info["speed"] > 0.05:
                        parts.append(tr("速率 {value:.1f}x", value=info['speed']))
                    parts.append(tr("已用 {value}", value=format_clock(info['elapsed'])))
                    if info["eta_s"] is not None:
                        parts.append(tr("预计剩余 {value}", value=format_clock(info['eta_s'])))
                    if info["bytes"] > 0:
                        parts.append(format_size(info["bytes"]))
                    self.transcode_lbl.configure(text=" · ".join(parts))
                elif kind == "transcode_done":
                    gen, pre = data
                    if gen != self._transcode_gen:
                        try:
                            pre.path.unlink(missing_ok=True)
                        except OSError:
                            pass
                        continue
                    self.transcoding = False
                    self.transcode_bar.grid_remove()
                    self.preconverted = pre
                    self._owned_temp_files.add(pre.path)
                    self.view_mode = "output"
                    self.autoplay_on_audio = True
                    self._sync_toolbar()
                    self._load_static_frame(self.current_pos)
                    self.status_lbl.configure(text=self._default_status())
                    self._prepare_audio(for_output=True)
                elif kind == "transcode_cancelled":
                    if data != self._transcode_gen:
                        continue
                    self.transcoding = False
                    self.transcode_bar.grid_remove()
                    self._sync_toolbar()
                    self.status_lbl.configure(text=tr("已取消转码，可继续调整画面设置。"))
                elif kind == "transcode_error":
                    gen, err = data
                    if gen != self._transcode_gen:
                        continue
                    self.transcoding = False
                    self.transcode_bar.grid_remove()
                    self._sync_toolbar()
                    self.status_lbl.configure(text=tr("视频转码失败，请检查源文件。"))
                    messagebox.showerror(tr("视频转码失败"), err, parent=self)
        except Empty:
            pass

        if self.playing:
            now_s = self._clock_seconds()
            self.current_pos = now_s
            if not self.dragging:
                self.pos_var.set(min(now_s, self.duration))
                self.time_lbl.configure(text=f"{format_clock(now_s)} / {format_clock(self.duration)}")
            if self.streamer is not None:
                latest = None
                if self.pending_frame is not None and self.pending_frame[0] <= now_s + 0.03:
                    latest = self.pending_frame
                    self.pending_frame = None
                while self.pending_frame is None:
                    try:
                        cand = self.streamer.frames.get_nowait()
                    except Empty:
                        break
                    if cand[0] <= now_s + 0.03:
                        latest = cand
                    else:
                        self.pending_frame = cand
                        break
                if latest is not None:
                    self._render_screen_frame(latest[1], latest[0], overlay_subtitles=(self.view_mode != "output"))
                elif self.streamer.eof.is_set() and self.pending_frame is None and (
                        self.duration <= 0 or now_s >= self.duration - 0.15):
                    self.playing = False
                    self._stop_stream()
                    self.audio.stop(keep_temp=True)
                    self.play_btn.configure(text=tr("▶ 重播"))
                    self.status_lbl.configure(text=tr("试看结束。"))

        if self.winfo_exists():
            self.timer = self.after(33, self._tick)

    def close(self):
        self.decode_cancel.set()
        self._transcode_cancel.set()
        job, self._audio_job = self._audio_job, None
        if job is not None:
            # The decoder may still hold the source, which can be a file on the iPod. Once the window is gone
            # nothing should, or ejecting right afterwards finds the device in use.
            job[2].join(timeout=2)
        if self.timer is not None:
            try:
                self.after_cancel(self.timer)
            except tk.TclError:
                pass
            self.timer = None
        self._stop_stream()
        self.audio.stop()
        # Clean up any unaccepted temporary preconverted files created in this session.
        for orphan in list(self._owned_temp_files):
            try:
                Path(orphan).unlink(missing_ok=True)
            except OSError:
                pass
        self._owned_temp_files.clear()
        self.photo = None
        self._source_frame = None
        theme.release_tk_vars(self)
        if self.winfo_exists():
            self.destroy()
        if self.previous_grab and self.previous_grab.winfo_exists():
            self.previous_grab.grab_set()
