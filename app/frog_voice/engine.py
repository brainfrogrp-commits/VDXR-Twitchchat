"""BrainFrog's engine: watches the Twitch chat buffer and, on request, reads
whatever's new aloud -- strictly the messages, no commentary mixed in. He can
also just talk: a wake-word question or a bit of chat gets a real, in-character
reply instead of a chat reading."""

import collections
import logging
import random
import threading
import time
from typing import Optional, Tuple

from frog_voice import config, inworld, llm, persona, pipeline, streaming, twitch

log = logging.getLogger("brainfrog")

# Fixed lines that never touch the language model, so they play almost
# instantly (and don't cost an API call for something this simple).
PHRASES = {
    "greeting": ["Hopped into chat, ready to read!", "I'm in chat and ready to go."],
    "chat_off": ["I'm not connected to a chat right now."],
    "chat_down": ["I can't reach chat right now."],
    "chat_quiet": ["Chat's been quiet for a bit."],
    "nudge": ["Hey, chat's picked up a bit -- a few new messages whenever you want to hear them.",
              "Just so you know, there's some new messages in chat waiting for you."],
}


class Engine:
    def __init__(self):
        self.log = collections.deque(maxlen=60)
        self.status = "idle"
        self._busy = threading.Lock()
        self._cursor = 0
        # None means "never" -- not 0.0: time.monotonic()'s baseline is unspecified and can be
        # small (e.g. right after boot), so "now - 0.0" is not reliably "a long time ago".
        self._last_read_t: Optional[float] = None
        self._last_nudge_t: Optional[float] = None
        self._phrase_cache = {}
        self._greeted_channel = None
        self.history = collections.deque(maxlen=6)  # recent (you, frog) turns, for conversational replies
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.last_done = 0.0  # monotonic time the last reading finished (lets a mic listener avoid our own voice)

    # --- logging for the web page ---
    def note(self, kind: str, text: str) -> None:
        self.log.append({"t": time.time(), "kind": kind, "text": text})
        log.info("%s: %s", kind, text)

    # --- the watch loop ---
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception as e:
                self.note("error", str(e))
            self._stop.wait(1.0)

    def _tick(self) -> None:
        cfg = config.load()
        if not cfg["twitch_enabled"] or not cfg["twitch_channel"].strip():
            return
        st = twitch.chat.status()
        if st["state"] != "connected":
            self._greeted_channel = None
            return
        if self._greeted_channel != st["channel"]:
            self._greeted_channel = st["channel"]
            self._cursor = twitch.chat.latest_seq()  # don't read the backlog, only what arrives from now on
            self._last_read_t = time.monotonic()  # start the idle clock from when we actually connected
            self._in_thread(self._say_phrase, "greeting")
            return
        self._maybe_nudge(cfg)
        if not cfg["auto_read_enabled"]:
            return
        if self._busy.locked():
            return
        now = time.monotonic()
        if self._last_read_t is not None and now - self._last_read_t < cfg["min_gap_s"]:
            return
        messages, cursor = twitch.chat.since(self._cursor)
        if not messages:
            return
        batch = messages[-cfg["max_batch"]:]
        skipped = len(messages) - len(batch)
        self._cursor = cursor
        self._last_read_t = now
        self._in_thread(self._run_guarded, self._read_batch, batch, skipped)

    @staticmethod
    def _idle_for(t: Optional[float], seconds: float, now: float) -> bool:
        """True if `t` (a monotonic timestamp, or None for "never happened") is
        at least `seconds` in the past."""
        return t is None or now - t >= seconds

    def _maybe_nudge(self, cfg: dict) -> None:
        """A light proactive nudge -- not a full reading -- when chat has piled
        up and you haven't asked in a while. Costs no API call."""
        if not cfg["nudge_enabled"] or self._busy.locked():
            return
        now = time.monotonic()
        idle_s = cfg["nudge_idle_minutes"] * 60
        if not self._idle_for(self._last_read_t, idle_s, now) or not self._idle_for(self._last_nudge_t, idle_s, now):
            return
        unread, _ = twitch.chat.since(self._cursor)
        if len(unread) < cfg["nudge_min_messages"]:
            return
        self._last_nudge_t = now
        self._in_thread(self._say_phrase, "nudge")

    # --- speaking ---
    def _system_chat(self, cfg: dict) -> str:
        """The strict, no-commentary persona used only for reading chat messages aloud."""
        return persona.build_system_prompt(cfg["persona_extra"], mode="chat")

    def _system_talk(self, cfg: dict) -> str:
        """The full personality, used for an actual conversation (wake word + a question or chit-chat)."""
        return persona.build_system_prompt(cfg["persona_extra"], mode="talk")

    def speak(self, cfg: dict, text: str, voice_id: str = "") -> None:
        self.status = "speaking"
        pipeline.speak(cfg, iter(inworld.split_text(text)), voice_id)

    def _stream_reply(self, cfg: dict, messages: list, max_tokens: int) -> Tuple[Optional[str], dict]:
        t0 = time.monotonic()
        marks = {}
        parts = []

        def fragments():
            for fragment in llm.chat_stream(cfg, messages, max_tokens):
                marks.setdefault("first_words", time.monotonic() - t0)
                parts.append(fragment)
                yield fragment

        def audio_started():
            marks.setdefault("first_audio", time.monotonic() - t0)
            self.status = "speaking"

        pipeline.speak(cfg, streaming.sentences(fragments()), "", on_first_audio=audio_started)
        return "".join(parts).strip() or None, marks

    def _note_timing(self, marks: dict) -> None:
        bits = []
        if "first_words" in marks:
            bits.append(f"model's first words {marks['first_words']:.1f}s")
        if "first_audio" in marks:
            bits.append(f"first sound {marks['first_audio']:.1f}s after that")
        if bits:
            self.note("info", "Speed: " + ", ".join(bits))

    def _read_batch(self, messages, skipped: int) -> None:
        cfg = config.load()
        self.status = "thinking"
        pronunciations = twitch.parse_pronunciations(cfg["name_pronunciations"])
        prompt = twitch.chat_prompt(messages, skipped, pronunciations)
        reply, marks = self._stream_reply(
            cfg,
            [{"role": "system", "content": self._system_chat(cfg)}, {"role": "user", "content": prompt}],
            min(450, 70 * len(messages) + 90),
        )
        if reply:
            self.note("frog", reply)
        self._note_timing(marks)

    def read_now(self) -> None:
        """Triggered by the settings page, the wake word, or "what's chat saying": read
        whatever's new since the last time anything was read -- never the same message
        twice. The quick "nothing to read" replies are said directly (no API call
        involved); only the actual LLM+TTS reading is handed off to a thread."""
        cfg = config.load()
        if not cfg["twitch_enabled"] or not cfg["twitch_channel"].strip():
            self._say_fixed(cfg, PHRASES["chat_off"][0])
            return
        if twitch.chat.status()["state"] != "connected":
            self._say_fixed(cfg, PHRASES["chat_down"][0])
            return
        messages, cursor = twitch.chat.since(self._cursor)
        if not messages:
            self._say_fixed(cfg, PHRASES["chat_quiet"][0])
            return
        batch = messages[-cfg["max_batch"]:]
        skipped = len(messages) - len(batch)
        self._cursor = cursor
        self._last_read_t = time.monotonic()
        self._in_thread(self._run_guarded, self._read_batch, batch, skipped)

    def respond(self, question: str) -> None:
        """An actual conversational reply -- wake word plus a question, or just chit-chat.
        Unlike reading chat, BrainFrog's full personality is free to banter here."""
        cfg = config.load()
        messages = [{"role": "system", "content": self._system_talk(cfg)}]
        for you, frog in self.history:
            messages += [{"role": "user", "content": you}, {"role": "assistant", "content": frog}]
        messages.append({"role": "user", "content": question})
        self.status = "thinking"
        reply, marks = self._stream_reply(cfg, messages, 200)
        if reply:
            self.history.append((question, reply))
            self.note("frog", reply)
        self._note_timing(marks)

    def ask(self, question: str) -> None:
        """A question or bit of chat picked up by the wake-word listener."""
        self.note("you", question)
        self._in_thread(self._run_guarded, self.respond, question)

    # --- plumbing ---
    def is_busy(self) -> bool:
        return self._busy.locked()

    def _in_thread(self, fn, *args) -> None:
        threading.Thread(target=fn, args=args, daemon=True).start()

    def _run_guarded(self, fn, *args) -> None:
        if not self._busy.acquire(blocking=False):
            self.note("info", "Still busy with the last reading.")
            return
        try:
            fn(*args)
        except Exception as e:
            self.note("error", str(e))
        finally:
            self.status = "idle"
            self.last_done = time.monotonic()
            self._busy.release()

    def _say_fixed(self, cfg: dict, text: str) -> None:
        key = (cfg["inworld_voice_id"], cfg["inworld_model_id"], cfg["speaking_rate"], text)
        if key not in self._phrase_cache:
            try:
                self._phrase_cache[key] = inworld.synthesize_chunk(cfg, text)
            except Exception as e:
                self.note("error", str(e))
                return
        self.note("frog", text)
        self.status = "speaking"
        try:
            from frog_voice import speech_io

            speech_io.play_mp3(self._phrase_cache[key], cfg["volume"])
        finally:
            self.status = "idle"

    def _say_phrase(self, kind: str) -> None:
        self._say_fixed(config.load(), random.choice(PHRASES[kind]))

    def prepare_phrases(self) -> None:
        """Synthesize the fixed lines ahead of time so they play instantly."""
        cfg = config.load()
        if not (cfg["inworld_api_key"] and cfg["inworld_voice_id"]):
            return
        for lines in PHRASES.values():
            for text in lines:
                key = (cfg["inworld_voice_id"], cfg["inworld_model_id"], cfg["speaking_rate"], text)
                if key not in self._phrase_cache:
                    try:
                        self._phrase_cache[key] = inworld.synthesize_chunk(cfg, text)
                    except Exception as e:
                        self.note("error", f"Couldn't prepare a phrase: {e}")
                        return


engine = Engine()
