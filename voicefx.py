# meta developer: @hardst1ly
# requires: aiohttp
"""VoiceFX — speech-to-speech conversion with two preset voice categories."""
import asyncio
import base64
import html
import io
import random
import shutil
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from .. import loader, utils


@loader.tds
class VoiceFXMod(loader.Module):
    """Мужской и женский голос через ElevenLabs или Chatterbox."""
    strings = {"name": "VoiceFX"}
    VERSION = "1.2.0"
    MAX_INPUT = 8 * 1024 * 1024
    MAX_OUTPUT = 16 * 1024 * 1024
    VOICES = {
        "eleven": {
            "male": ("JBFqnCBsd6RMkjVDRZzb", "onwK4e9ZLuTAKqWW03F9"),
            "female": ("EXAVITQu4vr4xnSDxMaL", "XB0fDUnXU5powFXDhCwa"),
        },
        "fal": {"male": ("Carl", "Richard"), "female": ("Aurora", "Vicky")},
    }

    def __init__(self):
        self.config = loader.ModuleConfig(
            loader.ConfigValue("provider", "eleven", "Провайдер: eleven или fal. fal тарифицируется отдельно.",
                               validator=loader.validators.Choice(["eleven", "fal"])),
            loader.ConfigValue("tts_engine", "piper", "Озвучка: piper — локально без квот; api — выбранный облачный провайдер.",
                               validator=loader.validators.Choice(["piper", "api"])),
            loader.ConfigValue("piper_root", "/data/runtime/voicefx-piper", "Папка локального Piper с venv и models."),
            loader.ConfigValue("tts_gender", "female", "Голос для озвучки текста по умолчанию.",
                               validator=loader.validators.Choice(["male", "female"])),
            loader.ConfigValue("tts_destination", "chat", "Куда отправлять озвучку: chat — текущий чат, saved — Избранное.",
                               validator=loader.validators.Choice(["chat", "saved"])),
            loader.ConfigValue("eleven_key", "", "API-ключ ElevenLabs.",
                               validator=loader.validators.Hidden()),
            loader.ConfigValue("fal_key", "", "API-ключ fal.ai.",
                               validator=loader.validators.Hidden()),
            loader.ConfigValue("allow_paid_fal", False, "Разрешить платные запросы к fal.ai.",
                               validator=loader.validators.Boolean()),
            loader.ConfigValue("adaptive", True, "Запоминать оценки голосов локально, без записи аудио.",
                               validator=loader.validators.Boolean()),
            loader.ConfigValue("max_seconds", 60, "Максимальная длительность аудио.",
                               validator=loader.validators.Integer(minimum=1, maximum=180)),
        )
        self._lock = asyncio.Lock()

    async def client_ready(self):
        self._owner = int((await self._client.get_me()).id)

    def _choose(self, provider, gender):
        choices = self.VOICES[provider][gender]
        if not self.config["adaptive"]:
            return choices[0]
        ratings = self.get("ratings_v1", {}) or {}
        def score(voice):
            good, bad = ratings.get(provider + ":" + voice, [0, 0])
            return random.betavariate(1 + good, 1 + bad)
        return max(choices, key=score)

    async def _read(self, response, limit):
        result = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            result.extend(chunk)
            if len(result) > limit:
                raise ValueError("Ответ API превышает лимит размера")
        return bytes(result)

    async def _status(self, response, provider):
        if response.status in (401, 403):
            raise ValueError(provider + ": проверь API-ключ и доступ к модели")
        if response.status == 402:
            raise ValueError(provider + ": требуется оплата или закончились кредиты")
        if response.status == 429:
            raise ValueError(provider + ": лимит запросов. Попробуй позже")
        if response.status >= 400 or response.status < 200:
            raise ValueError("{}: HTTP {}".format(provider, response.status))

    async def _eleven(self, http, data, voice):
        key = str(self.config["eleven_key"]).strip()
        if not key:
            raise ValueError("Укажи eleven_key в .config VoiceFX")
        form = aiohttp.FormData()
        form.add_field("audio", data, filename="source.wav", content_type="audio/wav")
        form.add_field("model_id", "eleven_multilingual_sts_v2")
        async with http.post(
            "https://api.elevenlabs.io/v1/voice-changer/" + voice,
            params={"output_format": "mp3_44100_128"},
            headers={"xi-api-key": key}, data=form, allow_redirects=False
        ) as response:
            await self._status(response, "ElevenLabs")
            return await self._read(response, self.MAX_OUTPUT)

    async def _fal(self, http, data, voice):
        if not self.config["allow_paid_fal"]:
            raise ValueError("fal.ai платный. Разреши allow_paid_fal в .config VoiceFX")
        key = str(self.config["fal_key"]).strip()
        if not key:
            raise ValueError("Укажи fal_key в .config VoiceFX")
        payload = {
            "source_audio_url": "data:audio/wav;base64," + base64.b64encode(data).decode("ascii"),
            "target_voice": voice, "high_quality_audio": False,
        }
        async with http.post(
            "https://fal.run/resemble-ai/chatterboxhd/speech-to-speech",
            json=payload, headers={"Authorization": "Key " + key},
            allow_redirects=False
        ) as response:
            await self._status(response, "fal.ai")
            import json
            obj = json.loads(await self._read(response, 1024 * 1024))
        return await self._fal_audio(http, obj)

    async def _fal_audio(self, http, obj):
        url = obj.get("audio", {}).get("url", "")
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if (parsed.scheme != "https" or parsed.username or parsed.password
                or parsed.port not in (None, 443)
                or not (host == "fal.media" or host.endswith(".fal.media"))):
            raise ValueError("API вернул неподдерживаемый адрес аудио")
        async with http.get(url, allow_redirects=False) as response:
            await self._status(response, "fal.ai audio")
            return await self._read(response, self.MAX_OUTPUT)

    async def _tts_eleven(self, http, text, voice):
        key = str(self.config["eleven_key"]).strip()
        if not key:
            raise ValueError("Укажи eleven_key в .config VoiceFX")
        async with http.post(
            "https://api.elevenlabs.io/v1/text-to-speech/" + voice,
            params={"output_format": "mp3_44100_128"},
            headers={"xi-api-key": key},
            json={"text": text, "model_id": "eleven_multilingual_v2"},
            allow_redirects=False
        ) as response:
            await self._status(response, "ElevenLabs TTS")
            return await self._read(response, self.MAX_OUTPUT)

    async def _tts_fal(self, http, text, voice):
        if not self.config["allow_paid_fal"]:
            raise ValueError("fal.ai платный. Разреши allow_paid_fal в .config VoiceFX")
        key = str(self.config["fal_key"]).strip()
        if not key:
            raise ValueError("Укажи fal_key в .config VoiceFX")
        async with http.post(
            "https://fal.run/resemble-ai/chatterboxhd/text-to-speech",
            json={"text": text, "voice": voice, "high_quality_audio": False},
            headers={"Authorization": "Key " + key}, allow_redirects=False
        ) as response:
            await self._status(response, "fal.ai TTS")
            import json
            obj = json.loads(await self._read(response, 1024 * 1024))
        return await self._fal_audio(http, obj)

    async def _piper(self, text, gender, folder):
        root = Path(str(self.config["piper_root"])).expanduser()
        python = root / "venv" / "bin" / "python"
        voice = "ru_RU-dmitri-medium" if gender == "male" else "ru_RU-irina-medium"
        model = root / "models" / (voice + ".onnx")
        if not python.is_file() or not model.is_file() or not Path(str(model) + ".json").is_file():
            raise ValueError("Piper не установлен полностью. См. VOICEFX.md в репозитории modules")
        source = folder / "text.txt"
        source.write_text(text, encoding="utf-8")
        output = folder / "output"
        proc = await asyncio.create_subprocess_exec(
            str(python), "-m", "piper", "-m", str(model), "-f", str(output),
            "--input-file", str(source),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE)
        try:
            _, err = await asyncio.wait_for(proc.communicate(), 180)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise
        if proc.returncode or not output.is_file():
            raise ValueError("Piper: " + err.decode("utf-8", "replace")[-350:])
        if output.stat().st_size > self.MAX_OUTPUT:
            raise ValueError("Слишком длинная озвучка")
        return voice

    async def _speak(self, message, text, gender):
        text = text.strip()
        if not text or len(text) > 4000:
            raise ValueError("Введи текст от 1 до 4000 символов")
        if not shutil.which("ffmpeg"):
            raise ValueError("FFmpeg не найден в окружении Hikka")
        provider = str(self.config["provider"])
        engine = str(self.config["tts_engine"])
        voice = None if engine == "piper" else self._choose(provider, gender)
        destination = "me" if self.config["tts_destination"] == "saved" else message.chat_id
        async with self._lock:
            with tempfile.TemporaryDirectory(prefix="voicefx-tts-") as folder:
                p = Path(folder)
                if engine == "piper":
                    voice = await self._piper(text, gender, p)
                else:
                    timeout = aiohttp.ClientTimeout(total=180, connect=15)
                    async with aiohttp.ClientSession(timeout=timeout) as http:
                        if provider == "eleven":
                            result = await self._tts_eleven(http, text, voice)
                        else:
                            result = await self._tts_fal(http, text, voice)
                    (p / "output").write_bytes(result)
                await self._ffmpeg([
                    "-i", str(p / "output"), "-vn", "-ac", "1", "-ar", "48000",
                    "-c:a", "libopus", "-b:a", "48k", str(p / "voice.ogg")])
                audio = io.BytesIO((p / "voice.ogg").read_bytes())
                audio.name = "voicefx.ogg"
                sent = await self._client.send_file(
                    destination, audio, voice_note=True,
                    caption="VoiceFX · AI", parse_mode=None)
            self.set("last_v1", {"provider": provider, "voice": voice,
                                 "id": sent.id, "rated": False} if engine == "api" else {})
        await utils.answer(message, "✅ Озвучено" + (" · в Избранном" if destination == "me" else ""))

    async def _ffmpeg(self, args):
        proc = await asyncio.create_subprocess_exec(
            shutil.which("ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "error",
            "-y", *args, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL)
        try:
            await asyncio.wait_for(proc.wait(), timeout=90)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise
        if proc.returncode:
            raise ValueError("FFmpeg не смог обработать аудио")

    async def _convert(self, message, gender, provider):
        if not shutil.which("ffmpeg"):
            raise ValueError("FFmpeg не найден в окружении Hikka")
        if provider == "fal" and not self.config["allow_paid_fal"]:
            raise ValueError("fal.ai платный. Сначала разреши его в .config VoiceFX")
        reply = await message.get_reply_message()
        if not reply or not (getattr(reply, "voice", None) or getattr(reply, "audio", None)):
            raise ValueError("Ответь на своё голосовое или аудио командой .fx " + gender)
        if not reply.out or reply.sender_id != self._owner:
            raise ValueError("Обрабатываются только твои собственные аудиозаписи")
        if getattr(reply, "fwd_from", None):
            raise ValueError("Пересланные чужие записи не обрабатываются")
        if getattr(reply, "noforwards", False) or getattr(await reply.get_chat(), "noforwards", False):
            raise ValueError("Исходный чат запрещает сохранение медиа")
        if (getattr(reply.file, "size", 0) or 0) > self.MAX_INPUT:
            raise ValueError("Аудио больше 8 МиБ")
        duration = getattr(reply.file, "duration", None)
        if duration and duration > self.config["max_seconds"]:
            raise ValueError("Аудио длиннее лимита в .config")
        voice = self._choose(provider, gender)
        async with self._lock:
            raw = await reply.download_media(file=bytes)
            if not raw or len(raw) > self.MAX_INPUT:
                raise ValueError("Пустой или слишком большой файл")
            with tempfile.TemporaryDirectory(prefix="voicefx-") as folder:
                p = Path(folder)
                (p / "source").write_bytes(raw)
                await self._ffmpeg([
                    "-i", str(p / "source"), "-t", str(self.config["max_seconds"]),
                    "-vn", "-ac", "1", "-ar", "24000", "-c:a", "pcm_s16le", str(p / "input.wav")])
                data = (p / "input.wav").read_bytes()
                timeout = aiohttp.ClientTimeout(total=180, connect=15)
                async with aiohttp.ClientSession(timeout=timeout) as http:
                    result = await (self._eleven(http, data, voice) if provider == "eleven"
                                    else self._fal(http, data, voice))
                (p / "output").write_bytes(result)
                await self._ffmpeg([
                    "-i", str(p / "output"), "-vn", "-ac", "1", "-ar", "48000",
                    "-c:a", "libopus", "-b:a", "48k", str(p / "voice.ogg")])
                audio = io.BytesIO((p / "voice.ogg").read_bytes())
                audio.name = "voicefx.ogg"
                sent = await self._client.send_file(
                    "me", audio, voice_note=True,
                    caption="VoiceFX · AI · " + gender + " · " + provider, parse_mode=None)
            self.set("last_v1", {"provider": provider, "voice": voice, "id": sent.id, "rated": False})
        await utils.answer(message, "✅ VoiceFX: результат в Избранном. Оценка: .fx good / .fx bad")

    @loader.owner
    async def fxcmd(self, message):
        """Текст → голос; male/female [текст или провайдер]; good/bad; stats; help."""
        if not message.out or message.sender_id != self._owner:
            return
        raw = (utils.get_args_raw(message) or "help").strip()
        head = raw.split(maxsplit=1)
        action = head[0].lower() if head else "help"
        rest = head[1] if len(head) == 2 else ""
        parts = raw.lower().split()
        try:
            if action == "tts":
                head = rest.split(maxsplit=1)
                if head and head[0].lower() in ("male", "female"):
                    await self._speak(message, head[1] if len(head) == 2 else "", head[0].lower())
                else:
                    await self._speak(message, rest, str(self.config["tts_gender"]))
                return
            if action in ("male", "female"):
                if rest and rest.lower() not in self.VOICES:
                    await self._speak(message, rest, action)
                    return
                provider = parts[1] if len(parts) == 2 else str(self.config["provider"])
                if provider not in self.VOICES or len(parts) > 2:
                    raise ValueError("Провайдер: eleven или fal")
                await self._convert(message, action, provider)
                return
            if action in ("good", "bad"):
                if not self.config["adaptive"]:
                    raise ValueError("Адаптация выключена в .config")
                async with self._lock:
                    last = self.get("last_v1", {}) or {}
                    if not last or last.get("rated"):
                        raise ValueError("Нет нового результата для оценки")
                    key = last["provider"] + ":" + last["voice"]
                    ratings = self.get("ratings_v1", {}) or {}
                    counts = list(ratings.get(key, [0, 0]))
                    counts[0 if action == "good" else 1] += 1
                    ratings[key] = counts
                    self.set("ratings_v1", ratings)
                    last["rated"] = True
                    self.set("last_v1", last)
                out = "✅ Оценка сохранена. Следующие голоса будут подбираться с её учётом."
            elif action == "status" and not rest:
                root = Path(str(self.config["piper_root"])).expanduser()
                checks = [("Piper Python", root / "venv/bin/python")] + [(v, root / "models" / (v + ext)) for v in ("ru_RU-dmitri-medium", "ru_RU-irina-medium") for ext in (".onnx", ".onnx.json")]
                out = "🎙 <b>VoiceFX · Диагностика</b>\n" + "\n".join(("✅ " if path.is_file() else "❌ ") + label for label, path in checks) + "\n" + ("✅ FFmpeg" if shutil.which("ffmpeg") else "❌ FFmpeg") + "\nДвижок TTS: " + html.escape(str(self.config["tts_engine"]))
            elif action == "stats":
                ratings = self.get("ratings_v1", {}) or {}
                out = "🎙 <b>VoiceFX</b>\nПровайдер: {}\nАдаптация: {}\nОценок: {}".format(
                    self.config["provider"], "вкл" if self.config["adaptive"] else "выкл",
                    sum(sum(x) for x in ratings.values()))
            elif action == "reset":
                async with self._lock:
                    self.set("ratings_v1", {})
                    self.set("last_v1", {})
                out = "✅ Оценки сброшены"
            elif action == "help" and not rest:
                out = ("🎙 <b>VoiceFX v1.2</b>\n\n"
                       "<b>Озвучка текста (Piper, без ключей)</b>\n"
                       "<code>.fx status</code> — проверка установки\n"
                       "<code>.fx Привет, как дела?</code>\n"
                       "<code>.fx male Привет!</code>\n"
                       "<code>.fx female Привет!</code>\n"
                       "<code>.fx tts текст</code> — явная озвучка\n\n"
                       "<b>Изменение голосовых (ответом)</b>\n"
                       "<code>.fx male</code> — мужской голос\n"
                       "<code>.fx female</code> — женский голос\n"
                       "<code>.fx male eleven</code> — ElevenLabs\n"
                       "<code>.fx female fal</code> — Chatterbox (платный)\n"
                       "<code>.fx good / .fx bad</code> — оценка результата\n"
                       "<code>.fx stats</code> · <code>.fx reset</code>\n"
                       "<code>.config VoiceFX</code> — ключи и настройки\n\n"
                       "Ответь на своё аудио. Оно отправится выбранному API. "
                       "Преобразованные голосовые приходят в Избранное. Озвучка текста — в текущий чат или Избранное (tts_destination). Адаптация хранит только оценки.")
            else:
                await self._speak(message, raw, str(self.config["tts_gender"]))
                return
            await utils.answer(message, out)
        except Exception as exc:
            reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            await utils.answer(message, "❌ <b>VoiceFX:</b> " + html.escape(reason))
