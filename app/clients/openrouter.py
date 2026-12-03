import json
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote

import httpx
from pydantic import BaseModel

from app.briefs import MAX_DURATION, MIN_DURATION, Brief, ModelReply, normalize_newlines
from app.lyric_review import LyricReviewReply, label_lines
from app.usage import Usage, completion_usage


BASE_URL = "https://openrouter.ai/api/v1"
PROMPT = Path(__file__).resolve().parents[1] / "resources" / "song_brief_prompt.md"
REVIEW_PROMPT = PROMPT.with_name("lyric_review_prompt.md")
RUNWARE_PROMPT = PROMPT.with_name("song_brief_runware.md")


class OpenRouterError(ValueError):
    """Operator-facing message with no request text or provider response body."""


class RequestedDurationError(OpenRouterError):
    """The listener's explicit track length falls outside the generator's range."""


def _parse_reply(body, instrumental: bool | None) -> Brief | None:
    choice = body["choices"][0]
    if choice.get("finish_reason") == "content_filter" or choice["message"].get("refusal"):
        return None
    reply = ModelReply.model_validate_json(choice["message"]["content"])
    if reply.reject:
        return None
    if instrumental is not None and reply.instrumental != instrumental:
        raise ValueError("The generated brief uses the wrong vocal mode.")
    if reply.instrumental and reply.lyrics != "":
        raise ValueError("Instrumental drafts must have empty lyrics.")
    if reply.duration is not None and not MIN_DURATION <= reply.duration <= MAX_DURATION:
        raise RequestedDurationError(
            f"В заявке указана длительность {reply.duration} с. Укажите от {MIN_DURATION} до "
            f"{MAX_DURATION} с или оставьте длительность на выбор ACE-Step."
        )
    return Brief.model_validate(reply.model_dump(exclude={"reject"}))


class OpenRouter:
    def __init__(self, http: httpx.AsyncClient, model: str, api_key: str, effort: str):
        self.http = http
        self.model = model
        self.headers = {"Authorization": f"Bearer {api_key}"}
        self.effort = effort
        self.send_reasoning = True
        self.prompt = PROMPT.read_text(encoding="utf-8")
        self.runware_prompt = RUNWARE_PROMPT.read_text(encoding="utf-8")
        self.review_prompt = REVIEW_PROMPT.read_text(encoding="utf-8")

    async def check_model(self, *, for_review: bool = False) -> None:
        author, _, slug = self.model.partition("/")
        if not author or not slug:
            raise OpenRouterError("Укажите идентификатор модели OpenRouter в формате автор/модель.")
        url = f"{BASE_URL}/models/{quote(author, safe='')}/{quote(slug, safe='')}/endpoints"
        try:
            response = await self.http.get(url, headers=self.headers, timeout=8)
            if response.status_code == 404:
                raise OpenRouterError("OpenRouter не нашёл выбранную модель. Проверьте её идентификатор в настройках.")
            response.raise_for_status()
        except httpx.HTTPError:
            raise OpenRouterError("Не удалось проверить модель OpenRouter. Проверьте подключение и ключ API.") from None
        try:
            endpoints = response.json()["data"]["endpoints"]
            parameters = [item.get("supported_parameters") or [] for item in endpoints]
            schema_providers = [params for params in parameters if "structured_outputs" in params]
        except (ValueError, TypeError, KeyError, AttributeError):
            raise OpenRouterError("OpenRouter вернул некорректное описание модели.") from None
        if not schema_providers:
            raise OpenRouterError("У модели OpenRouter нет провайдера с поддержкой структурированных ответов.")
        if for_review:
            has_reasoning = any("reasoning" in params for params in schema_providers)
            if not has_reasoning and self.effort != "none":
                raise OpenRouterError("Модель проверки не поддерживает настройку рассуждения вместе со структурированным ответом. Выберите уровень none или другую модель.")
            # With none, models without a reasoning parameter can still serve strict JSON.
            self.send_reasoning = has_reasoning

    async def _completion(self, messages: list[dict], name: str, model: type[BaseModel],
                          on_usage: Callable[[Usage], None] | None):
        body = {
            "model": self.model,
            "messages": messages,
            "provider": {"require_parameters": True},
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": name, "strict": True, "schema": model.model_json_schema()},
            },
        }
        if self.send_reasoning:
            body["reasoning"] = {"effort": self.effort}
        try:
            response = await self.http.post(
                f"{BASE_URL}/chat/completions", headers=self.headers, json=body, timeout=45
            )
        except httpx.RequestError as exc:
            # After dispatch the provider may bill a completion whose reply was lost.
            if on_usage is not None and not isinstance(exc, (httpx.PoolTimeout, httpx.ConnectTimeout, httpx.ConnectError)):
                on_usage(completion_usage(None))
            raise OpenRouterError("Не удалось получить ответ OpenRouter. Проверьте подключение и попробуйте ещё раз.") from None
        try:
            reply = response.json(parse_float=Decimal)
        except ValueError:
            reply = None
        reported_usage = isinstance(reply, dict) and isinstance(reply.get("usage"), dict)
        if on_usage is not None and (response.is_success or reported_usage or response.is_server_error
                                     or response.status_code == 408):
            on_usage(completion_usage(reply))
        if not response.is_success:
            raise OpenRouterError(f"Ошибка OpenRouter (HTTP {response.status_code}). Проверьте ключ, модель и баланс.")
        return reply

    async def generate(self, request: str, *, on_usage: Callable[[Usage], None] | None = None,
                       instrumental: bool | None = None, engine: str = "ace_step") -> Brief:
        prompt = self.prompt
        if engine == "runware":
            prompt += "\n" + self.runware_prompt
        if instrumental is not None:
            mode = "true" if instrumental else "false"
            prompt += (f"\nFor this regeneration the streamer selected instrumental={mode}. "
                       "Use that mode for an accepted brief, even if the original request suggests another.")
        messages = [{"role": "system", "content": prompt}, {"role": "user", "content": request}]
        for _ in range(2):
            reply = await self._completion(messages, "song_brief", ModelReply, on_usage)
            try:
                brief = _parse_reply(reply, instrumental)
            except RequestedDurationError:
                raise
            except (ValueError, TypeError, KeyError, IndexError, AttributeError):
                messages[0] = {
                    "role": "system",
                    "content": prompt + "\nReturn valid JSON with every required field, the requested mode, and the specified value ranges.",
                }
                continue
            if brief is None:
                raise OpenRouterError("Запрос отклонён. Попробуйте другую тему для песни.")
            return brief
        raise OpenRouterError("Модель дважды вернула некорректный черновик. Попробуйте ещё раз.")

    async def review_lyrics(self, lyrics: str, *, on_usage: Callable[[Usage], None] | None = None) -> list[dict]:
        lyrics = normalize_newlines(lyrics)
        lines = label_lines(lyrics)
        messages = [{"role": "system", "content": self.review_prompt},
                    {"role": "user", "content": json.dumps(lines, ensure_ascii=False, separators=(",", ":"))}]
        reply = await self._completion(messages, "lyric_review", LyricReviewReply, on_usage)
        try:
            if reply.get("error"):
                raise OpenRouterError("OpenRouter сообщил об ошибке во время проверки.")
            choice = reply["choices"][0]
            if choice.get("error"):
                raise OpenRouterError("OpenRouter сообщил об ошибке во время проверки.")
            finish = choice.get("finish_reason")
            if finish == "length":
                raise OpenRouterError("Модель исчерпала лимит токенов ответа во время проверки.")
            message = choice.get("message") or {}
            if finish == "content_filter" or message.get("refusal"):
                raise OpenRouterError("Модель отказалась проверять этот текст.")
            if finish != "stop":
                raise OpenRouterError("OpenRouter не подтвердил завершение ответа модели.")
            content = message["content"]
        except (TypeError, KeyError, IndexError, AttributeError):
            raise OpenRouterError("OpenRouter вернул ответ без результата проверки.") from None
        try:
            data = json.loads(content)
        except (ValueError, TypeError, RecursionError):
            raise OpenRouterError("Модель вернула результат проверки с ошибкой в JSON.") from None
        try:
            review = LyricReviewReply.model_validate(data)
        except ValueError:
            raise OpenRouterError("Модель вернула замечания в неверном формате.") from None
        try:
            return review.verified_findings(lyrics, lines)
        except ValueError:
            raise OpenRouterError("Не удалось сопоставить замечания модели с фрагментами текста песни.") from None
