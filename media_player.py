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
from tkinter import ttk
import uuid
import wave

from imageio_ffmpeg import get_ffmpeg_exe
from PIL import Image, ImageTk

from cover_dialog import _fit_toplevel
import diagnostics
import system
import theme
import video_convert as vc


def format_clock(seconds):
    total = max(0, int(round(seconds or 0)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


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
            raise ValueError(f"无法解码音频用于试听。\n{detail}")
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
                raise OSError(f"无法打开音频播放设备（MCI {err}）。")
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


class VideoFrameStreamer:
    """Streams screen-sized RGB frames from FFmpeg starting at a given timestamp for smooth Tk preview playback."""

    def __init__(self, source, width, height, *, start_s=0.0, fps=15):
        self.source = Path(source).resolve(strict=True)
        self.width = width
        self.height = height
        self.start_s = max(0.0, float(start_s))
        self.fps = fps
        self.frame_bytes = width * height * 3
        self.frames = Queue(maxsize=8)
        self.stopped = Event()
        self.eof = Event()
        self._proc = None
        self._thread = Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        vf = (
            f"scale={self.width}:{self.height}:force_original_aspect_ratio=decrease,"
            f"pad={self.width}:{self.height}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,fps={self.fps}"
        )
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
    """Modal iPod-screen video preview player with synced audio, timeline scrubbing and optional live subtitles."""

    def __init__(self, parent, *, path, title="", profile=None, subtitle_path=None,
                 subtitle_font=vc.DEFAULT_SUBTITLE_FONT, subtitle_size=vc.DEFAULT_SUBTITLE_SIZE):
        super().__init__(parent)
        self.withdraw()
        self.title(f"视频试看 · {title or Path(path).name}")
        self.px = theme.scaler(parent)
        self.previous_grab = parent.grab_current()
        if parent.winfo_viewable():
            self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", self.close)

        self.path = Path(path).resolve(strict=True)
        self.profile = profile or vc.CLASSIC_VIDEO
        self.subtitle_font = subtitle_font
        self.subtitle_size = subtitle_size
        self.cues = ()
        if subtitle_path and Path(subtitle_path).is_file():
            try:
                self.cues = vc.parse_srt(subtitle_path)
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
        # Scale up 1.5x on desktop for comfortable viewing while preserving exact iPod screen aspect ratio.
        self.disp_w = self.px(round(self.screen_w * 1.5))
        self.disp_h = self.px(round(self.screen_h * 1.5))

        self.audio = AudioPlayer()
        self.streamer = None
        self.playing = False
        self.dragging = False
        self.play_start_wall = 0.0
        self.play_start_pos = 0.0
        self.current_pos = 0.0
        self.wav_ready = None
        self.decode_cancel = Event()
        self.pending_frame = None
        self.photo = None
        self.timer = None
        self.messages = Queue()

        self._layout()
        self.bind("<Escape>", lambda _: self.close())
        self.bind("<space>", lambda _: self.toggle_play())
        _fit_toplevel(self, parent, self.disp_w + self.px(44), self.disp_h + self.px(124),
                      self.disp_w + self.px(36), self.disp_h + self.px(110))
        self.deiconify()
        self.grab_set()
        theme.title_bar(self)
        self._load_static_frame(0.0)
        self.timer = self.after(30, self._tick)
        self._prepare_audio_and_play()

    def _layout(self):
        px = self.px
        self.configure(bg=theme.SURFACE)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        stage = tk.Frame(self, bg=theme.FLOW, padx=px(14), pady=px(14))
        stage.grid(row=0, sticky="nsew")
        self.canvas = tk.Canvas(stage, width=self.disp_w, height=self.disp_h, bg="#000000", bd=0,
                                highlightthickness=1, highlightbackground=theme.LINE)
        self.canvas.pack()

        ctrl = tk.Frame(self, bg=theme.BAR, padx=px(14), pady=px(10))
        ctrl.grid(row=1, sticky="ew")
        ctrl.columnconfigure(1, weight=1)
        self.play_btn = ttk.Button(ctrl, text="▶ 播放", width=8, command=self.toggle_play)
        self.play_btn.grid(row=0, column=0, padx=px(0, 10))
        self.pos_var = tk.DoubleVar(self, 0.0)
        self.slider = ttk.Scale(ctrl, from_=0.0, to=max(0.1, self.duration), variable=self.pos_var,
                                orient="horizontal", command=self._on_slide)
        self.slider.grid(row=0, column=1, sticky="ew")
        self.slider.bind("<ButtonPress-1>", self._drag_start)
        self.slider.bind("<ButtonRelease-1>", self._drag_end)
        self.time_lbl = tk.Label(ctrl, text=f"0:00 / {format_clock(self.duration)}", bg=theme.BAR,
                                 fg=theme.MUTED, font=(theme.FONT, 9))
        self.time_lbl.grid(row=0, column=2, padx=px(10, 0))
        self.status_lbl = tk.Label(ctrl, text=f"iPod 屏幕比例 {self.screen_w}×{self.screen_h}",
                                   bg=theme.BAR, fg=theme.MUTED, anchor="w", font=(theme.FONT, 8))
        self.status_lbl.grid(row=1, column=0, columnspan=3, sticky="ew", pady=px(5, 0))

    def _prepare_audio_and_play(self):
        if not self.has_audio:
            self.start_playback(0.0)
            return
        self.status_lbl.configure(text="正在准备试看音轨…")
        temp_dir = tempfile.TemporaryDirectory(prefix="ClassicDrop-play-")
        self.audio.set_temp_dir(temp_dir)
        wav_path = Path(temp_dir.name) / "audio.wav"
        source, cancel, msgs = self.path, self.decode_cancel, self.messages

        def worker():
            try:
                ok = decode_audio_wav(source, wav_path, cancelled=cancel.is_set)
                if ok and not cancel.is_set():
                    msgs.put(("audio_ready", wav_path))
            except Exception as exc:
                if not cancel.is_set():
                    msgs.put(("audio_fail", str(exc)))

        Thread(target=worker, daemon=True).start()

    def _render_frame(self, rgb_img, ts):
        lines = vc.active_subtitle_lines(self.cues, ts)
        composed = vc.composite_subtitle(rgb_img, lines, subtitle_font=self.subtitle_font,
                                         subtitle_size=self.subtitle_size) if lines else rgb_img
        if (composed.width, composed.height) != (self.disp_w, self.disp_h):
            resamp = Image.Resampling.BILINEAR if self.playing else Image.Resampling.LANCZOS
            composed = composed.resize((self.disp_w, self.disp_h), resamp)
        self.photo = ImageTk.PhotoImage(composed, master=self)
        self.canvas.delete("all")
        self.canvas.create_image(self.disp_w // 2, self.disp_h // 2, image=self.photo)

    def _load_static_frame(self, ts):
        try:
            frame = vc.extract_screen_frame(self.path, self.profile, ts)
            self._render_frame(frame, ts)
        except Exception:
            pass

    def start_playback(self, from_s=None):
        pos = self.current_pos if from_s is None else max(0.0, min(float(from_s), max(0.0, self.duration - 0.1)))
        self._stop_stream()
        self.current_pos = pos
        self.play_start_pos = pos
        self.play_start_wall = time.monotonic()
        self.streamer = VideoFrameStreamer(self.path, self.screen_w, self.screen_h, start_s=pos, fps=15)
        self.pending_frame = None
        if self.wav_ready is not None:
            try:
                self.audio.load_wav(self.wav_ready, duration_ms=int(self.duration * 1000),
                                    start_ms=int(pos * 1000), autoplay=True)
            except Exception:
                pass
        self.playing = True
        self.play_btn.configure(text="⏸ 暂停")
        self.status_lbl.configure(text=f"正在试看 · iPod 屏幕 {self.screen_w}×{self.screen_h}")

    def pause_playback(self):
        if not self.playing:
            return
        self.current_pos = self._clock_seconds()
        self.playing = False
        self._stop_stream()
        self.audio.pause()
        self.play_btn.configure(text="▶ 播放")

    def toggle_play(self):
        if self.playing:
            self.pause_playback()
        else:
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
                    self.wav_ready = data
                    self.start_playback(self.current_pos)
                elif kind == "audio_fail":
                    self.status_lbl.configure(text="音频不可用，已切换为静音试看。")
                    self.start_playback(self.current_pos)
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
                    self._render_frame(latest[1], latest[0])
                elif self.streamer.eof.is_set() and self.pending_frame is None and (
                        self.duration <= 0 or now_s >= self.duration - 0.15):
                    self.playing = False
                    self._stop_stream()
                    self.audio.stop(keep_temp=True)
                    self.play_btn.configure(text="▶ 重播")
                    self.status_lbl.configure(text="试看结束。")

        if self.winfo_exists():
            self.timer = self.after(33, self._tick)

    def close(self):
        self.decode_cancel.set()
        if self.timer is not None:
            try:
                self.after_cancel(self.timer)
            except tk.TclError:
                pass
            self.timer = None
        self._stop_stream()
        self.audio.stop()
        theme.release_tk_vars(self)
        if self.winfo_exists():
            self.destroy()
        if self.previous_grab and self.previous_grab.winfo_exists():
            self.previous_grab.grab_set()
