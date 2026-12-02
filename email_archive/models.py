"""Structured inference through local Ollama or an explicitly selected OpenAI model."""

import http.client
import json
import math
import os
import ssl
import time

from .storage import ArchiveError, json_text


CHAT_MODEL = "qwen3:14b"
EMBED_MODEL = "qwen3-embedding:0.6b"
EMBED_DIMENSIONS = 256
# Standard uncached USD per million tokens. Output usage includes reasoning tokens.
OPENAI_RATES = {"gpt-6.2-sol": (2, 10), "gpt-6.2-astra": (8, 40), "gpt-6-luna": (0.1, 0.5)}


def model_client(model):
    return OpenAI() if model in OPENAI_RATES else Ollama()


def estimated_cost(model, input_tokens, output_tokens):
    input_rate, output_rate = OPENAI_RATES.get(model, (0, 0))
    return round((input_rate * input_tokens + output_rate * output_tokens) / 1_000_000, 4)


class OpenAI:
    def __init__(self):
        self.key = os.environ.get("OPENAI_API_KEY", "").strip()
        if not self.key:
            raise ArchiveError("Set OPENAI_API_KEY in your terminal to use the selected OpenAI model.")

    def model_digest(self, model):
        return f"openai:{model}"

    def request(self, payload):
        headers = {"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"}
        body = json_text(payload).encode()
        trust_paths = ssl.get_default_verify_paths()
        if trust_paths.cafile is None and trust_paths.capath is None:
            from requests.certs import where

            context = ssl.create_default_context(cafile=where())
        else:
            context = ssl.create_default_context()
        for attempt in range(4):
            conn = http.client.HTTPSConnection("api.openai.com", timeout=180, context=context)
            delay = 0
            try:
                conn.request("POST", "/v1/responses", body, headers)
                with conn.getresponse() as response:
                    if response.status == 200:
                        return json.loads(response.read())
                    error = f"OpenAI returned HTTP {response.status}."
                    if response.status in {401, 403}:
                        raise ArchiveError(f"{error} Check your API key and its project’s model access.")
                    if response.status not in {408, 429, 500, 502, 503, 504}:
                        raise ArchiveError(error)
                    retry_after = response.getheader("Retry-After", "")
                    delay = int(retry_after) if retry_after.isdecimal() else 0
            except (OSError, http.client.HTTPException, ValueError):
                error = "Could not read a response from OpenAI. Check your connection and retry."
            finally:
                conn.close()
            if attempt < 3:
                time.sleep(max(delay, 2 ** attempt))
        raise ArchiveError(error)

    def chat_json(self, model, instruction, data, schema, thinking, max_tokens=384):
        response = self.request({
            "model": model, "instructions": instruction, "input": json_text(data),
            "store": False, "reasoning": {"effort": "high" if thinking else "medium"},
            "max_output_tokens": max_tokens + (4000 if thinking else 2000),
            "text": {"format": {"type": "json_schema", "name": "email_archive_result",
                                "strict": True, "schema": schema}},
        })
        try:
            if response["status"] != "completed":
                raise ValueError
            text = "".join(part["text"] for item in response["output"] if item["type"] == "message"
                           for part in item["content"] if part["type"] == "output_text")
            return json.loads(text), {key: int(response["usage"][key]) for key in ("input_tokens", "output_tokens")}
        except (KeyError, TypeError, ValueError):
            raise ArchiveError("OpenAI did not return a complete structured result.") from None


class Ollama:
    def __init__(self):
        try:
            self.port = int(os.environ.get("EMAIL_ARCHIVE_OLLAMA_PORT", "11434"))
        except ValueError:
            raise ArchiveError("Set EMAIL_ARCHIVE_OLLAMA_PORT to a local port number.") from None
        if not 1 <= self.port <= 65535:
            raise ArchiveError("Set EMAIL_ARCHIVE_OLLAMA_PORT to a local port number.")

    def request(self, path, payload=None):
        for attempt in range(3):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=300)
            try:
                if payload is None:
                    conn.request("GET", path)
                else:
                    conn.request("POST", path, json_text(payload).encode("utf-8"),
                                 {"Content-Type": "application/json"})
                with conn.getresponse() as response:
                    if response.status == 200:
                        return json.loads(response.read())
                    error = f"Ollama returned HTTP {response.status} for {path}."
                    if response.status not in {429, 500, 502, 503, 504}:
                        raise ArchiveError(error)
            except (OSError, http.client.HTTPException, ValueError):
                error = "Could not read a response from local Ollama. Check that it is running."
            finally:
                conn.close()
            if attempt < 2:
                time.sleep(2 ** attempt)
        raise ArchiveError(error)

    def model_digest(self, model):
        if model.casefold().endswith("-cloud") or ":cloud" in model.casefold() or "/" in model:
            raise ArchiveError("Choose an installed local Ollama model.")
        name = model if ":" in model else f"{model}:latest"
        for entry in self.request("/api/tags").get("models", []):
            if entry.get("name") == name and entry.get("digest"):
                details = self.request("/api/show", {"model": name})
                if details.get("remote_model") or details.get("remote_host"):
                    break
                return entry["digest"]
        raise ArchiveError(f"Local Ollama model {name} is unavailable. Pull a local model first.")

    def chat_json(self, model, instruction, data, schema, thinking, max_tokens=384):
        response = self.request("/api/chat", {
            "model": model, "stream": False, "format": schema, "think": thinking,
            "options": {"temperature": 0, "num_ctx": 16384, "num_predict": max_tokens + (2000 if thinking else 0)},
            "messages": [{"role": "system", "content": instruction},
                         {"role": "user", "content": json.dumps(data, ensure_ascii=False)}],
        })
        try:
            if response.get("done_reason") == "length":
                raise ValueError
            return json.loads(response["message"]["content"]), {
                "input_tokens": int(response.get("prompt_eval_count", 0)),
                "output_tokens": int(response.get("eval_count", 0)),
            }
        except (KeyError, TypeError, ValueError):
            raise ArchiveError("Ollama did not produce a complete structured result.") from None

    def embed(self, model, texts):
        response = self.request("/api/embed", {
            "model": model, "input": texts, "truncate": False, "dimensions": EMBED_DIMENSIONS,
        })
        try:
            vectors = response["embeddings"]
            if len(vectors) != len(texts):
                raise ValueError
            normalized = []
            for vector in vectors:
                if len(vector) != EMBED_DIMENSIONS:
                    raise ValueError
                norm = math.sqrt(math.fsum(value * value for value in vector))
                if not math.isfinite(norm) or norm == 0:
                    raise ValueError
                normalized.append([value / norm for value in vector])
            return normalized
        except (KeyError, TypeError, ValueError):
            raise ArchiveError("Ollama returned invalid embeddings. Use a model that supports 256 dimensions.") from None
