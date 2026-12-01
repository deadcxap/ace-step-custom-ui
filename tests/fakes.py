"""Offline upstream responses for panel integration and browser tests."""

import json
import subprocess
from email import policy
from email.parser import BytesParser
from functools import cache

import httpx


@cache
def test_audio_flac() -> bytes:
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=48000",
         "-t", "2", "-f", "flac", "pipe:1"],
        check=True, capture_output=True, timeout=10,
    ).stdout


class FakeServices:
    def __init__(self):
        self.supported = True
        self.reject = False
        self.instrumental = False
        self.drafts = 0
        self.reviews = []
        self.review_findings = []
        self.review_status = 200
        self.submissions = []
        self.held_tasks: set[int] = set()
        self.active = None
        self.polls = 0

    def transport(self):
        return httpx.MockTransport(self.handle)

    def handle(self, request):
        path = request.url.path
        if path == "/api/v1/key":
            return httpx.Response(200, json={"data": {"label": "demo"}})
        if path.startswith("/api/v1/models/") and path.endswith("/endpoints"):
            params = ["structured_outputs", "reasoning"] if self.supported else []
            return httpx.Response(200, json={"data": {"endpoints": [{"supported_parameters": params}]}})
        if path == "/api/v1/chat/completions":
            body = json.loads(request.content)
            if body["response_format"]["json_schema"]["name"] == "lyric_review":
                numbered_lines = json.loads(body["messages"][-1]["content"])
                self.reviews.append("\n".join(text for _, text in numbered_lines))
                if self.review_status != 200:
                    return httpx.Response(self.review_status, json={"error": "Review unavailable"})
                return httpx.Response(200, json={
                    "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"findings": self.review_findings})}}],
                    "usage": {"total_tokens": 30, "cost": 0.0001},
                })
            self.drafts += 1
            instructions = body["messages"][0]["content"]
            instrumental = self.instrumental
            if "the streamer selected instrumental=true" in instructions:
                instrumental = True
            elif "the streamer selected instrumental=false" in instructions:
                instrumental = False
            verse = "[Verse]\nКот проспал, трамвай ушёл\nОн пешком на смену шёл"
            chorus = "[Chorus]\nЛапы в руки, хвост трубой\nКот спешит на выходной"
            reply = {
                "reject": self.reject,
                "instrumental": instrumental,
                "style": ("Detroit techno, sequenced bass, metallic ride, filtered synth motif, instrumental"
                          if instrumental else "groove metal, downtuned guitar, pounding drums, raspy female vocals, raw production"),
                "bpm": 115, "time": "4", "duration": None,
                "lyrics": "" if instrumental else "\n\n".join([verse, chorus, verse, chorus]),
            }
            return httpx.Response(200, json={
                "choices": [{"message": {"content": json.dumps(reply)}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 80, "total_tokens": 200, "cost": 0.0012},
            })
        if path == "/release_task":
            assert self.active is None, "The panel submitted overlapping tasks"
            if request.headers["content-type"].startswith("multipart/"):
                header = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode()
                message = BytesParser(policy=policy.default).parsebytes(header + request.content)
                payload = {}
                for part in message.iter_parts():
                    key = part.get_param("name", header="content-disposition")
                    value = part.get_payload(decode=True)
                    payload[key] = value if part.get_filename() else value.decode()
            else:
                payload = json.loads(request.content)
            self.submissions.append(payload)
            self.active = len(self.submissions)
            self.polls = 0
            return httpx.Response(200, json={"data": {"task_id": str(self.active), "queue_position": 0}})
        if path == "/query_result":
            task = json.loads(request.content)["task_id_list"][0]
            assert task == str(self.active)
            stages = [
                (0.1, "Phase 1: Generating CoT metadata"), (0.5, "Phase 2: Generating audio codes"),
                (0.69, "Generating music"), (0.8, "Decoding audio"), (0.99, "Preparing audio data"),
            ]
            self.polls += 1
            if self.polls <= len(stages) or self.active in self.held_tasks:
                progress, stage = stages[min(self.polls, len(stages)) - 1]
                status, result = 0, [{"stage": stage, "progress": progress}]
            else:
                status, result = 1, [{"file": f"/v1/audio?path=song-{task}.flac"}]
                self.active = None
            return httpx.Response(200, json={"data": [{"task_id": task, "status": status,
                                                       "result": json.dumps(result)}]})
        if path == "/v1/stats":
            return httpx.Response(200, json={"data": {"jobs": {"queued": 0, "running": int(self.active is not None)},
                                                       "queue_size": 0}})
        if path == "/v1/audio":
            return httpx.Response(200, content=test_audio_flac(), headers={"Content-Type": "audio/flac"})
        raise AssertionError(f"Unexpected upstream request: {request.method} {path}")
