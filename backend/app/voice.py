"""Voice mode (speech-to-speech): a WebSocket between the browser and the Gemini Live API.

    browser --16 kHz PCM microphone audio--> this server --> Gemini Live
    browser <--24 kHz PCM speech + captions-- this server <-- Gemini Live

The server sits in the middle so GEMINI_API_KEY never reaches the browser and the user is authenticated
with the same Supabase token as every other endpoint.

Questions about the user's documents: Gemini can call the `ask_documents` tool. That runs the NORMAL RAG pipeline
(router -> retriever -> answer -> verifier, with the Redis answer cache), so spoken answers are grounded in
the user's own files. Each finished turn is saved to the chat history like a typed question.

Messages browser -> server:  binary = microphone PCM | {"type":"start","token","conversation_id"} first |
                             {"type":"pause"} (mic muted) | {"type":"stop"}
Messages server -> browser:  binary = speech PCM | {"type":"ready"} | {"type":"transcript","role","text"} |
                             {"type":"status","state"} | {"type":"interrupted"} | {"type":"turn_complete"} |
                             {"type":"saved","conversation_id"} | {"type":"error","message"}
"""
import asyncio, json, os, uuid
from typing import Awaitable, Callable
from fastapi import WebSocket, WebSocketDisconnect
from google.genai import types
from app import conversations as convs
from app.config import llm, GEMINI_LIVE_MODEL, GEMINI_LIVE_VOICE
from app.pipeline import run_pipeline

client = llm.gemini  # the shared Gemini client (same API key as everything else)

TOOL_NAME = "ask_documents"
MAX_SECONDS = int(os.getenv("VOICE_MAX_SECONDS") or 600)  # hard cap per session (Live audio sessions end after ~15 min anyway)
USE_DOCUMENTS = (os.getenv("VOICE_USE_DOCUMENTS") or "true").lower() not in ("0", "false", "no")
MAX_FRAME = 64 * 1024   # one microphone chunk is ~3 KB; anything much bigger is not from our client
HISTORY_MESSAGES = 6

SYSTEM_PROMPT = """You are the voice of a personal knowledge-base assistant. The user speaks to you and you answer out loud.
- For ANY question about the user's documents, files, photos, or what they contain or show, call the `ask_documents` tool with the
  question, then answer ONLY from what it returns. If it found nothing, say so plainly. If it says the answer could not
  be fully verified, mention that briefly.
- For greetings and small talk, answer directly.
- Speak naturally in the language the user speaks. Keep answers short (1 to 3 sentences) because they are heard,
  not read. Never read out markdown, links, brackets or source numbers."""


def tool_behavior(model: str):
    """Function-calling mode differs between Live models: gemini-3.8-live defaults to asynchronous calls, so we ask for
    the simple blocking mode (the model waits for the answer). The extended-thinking variant supports async only.
    Older Live models are blocking already and don't accept the field."""
    if "extended-thinking" in model:
        return types.Behavior.NON_BLOCKING
    if model.startswith("gemini-3.8-live"):
        return types.Behavior.BLOCKING
    return None


def live_config() -> types.LiveConnectConfig:
    tools = None
    if USE_DOCUMENTS:
        tools = [types.Tool(function_declarations=[types.FunctionDeclaration(
            name=TOOL_NAME,
            description="Searches the user's uploaded documents and returns a verified answer with sources. "
                        "Use it for any question about their documents.",
            parameters=types.Schema(type=types.Type.OBJECT, required=["question"], properties={
                "question": types.Schema(type=types.Type.STRING,
                                         description="The user's question, reworded so it makes sense on its own.")}),
            behavior=tool_behavior(GEMINI_LIVE_MODEL))])]
    return types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        system_instruction=SYSTEM_PROMPT,
        speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=GEMINI_LIVE_VOICE))),
        input_audio_transcription=types.AudioTranscriptionConfig(),   # so we can show (and save) what was said
        output_audio_transcription=types.AudioTranscriptionConfig(),
        tools=tools)


def friendly_error(e: Exception) -> str:
    text = f"{type(e).__name__} {e}".lower()
    if "429" in text or "quota" in text or "resource_exhausted" in text:
        return "Voice mode is busy right now (rate limit). Please try again in a minute."
    if "404" in text or "not found" in text or "not supported" in text:
        return "The voice model isn't available for your API key. Check GEMINI_LIVE_MODEL in .env."
    if "401" in text or "403" in text or "permission" in text or "api key" in text:
        return "Gemini refused the voice request. Check GEMINI_API_KEY."
    return "The voice connection was lost. Please start again."


class Turn:
    """What has been said so far in the current question/answer exchange."""
    def __init__(self):
        self.user = ""
        self.ai = ""
        self.answer: dict | None = None  # the pipeline's result, if the documents tool was used


async def run_voice(ws: WebSocket, user_id: str, conv_id: str | None, history: list[dict]) -> None:
    turn = Turn()
    state = {"conv_id": conv_id}
    jobs: dict[str, asyncio.Task] = {}   # running tool calls by id
    lock = asyncio.Lock()                # several tasks write to the same socket
    behavior = tool_behavior(GEMINI_LIVE_MODEL)

    async def out_json(obj: dict):
        async with lock:
            await ws.send_json(obj)

    async def out_bytes(data: bytes):
        async with lock:
            await ws.send_bytes(data)

    async def ask_documents(question: str) -> dict:
        """Runs the normal RAG pipeline and returns its final answer (+ sources, trace, verdict)."""
        text, sources, trace, verified = "", [], [], None
        async for ev in run_pipeline(question, user_id, list(history)):
            kind = ev["type"]
            if kind == "token":
                text += ev["text"]
            elif kind == "replace":
                text = ev["text"]
            elif kind == "verified":
                verified = ev["grounded"]
            elif kind == "trace":
                trace.append({k: ev[k] for k in ("agent", "detail", "ms")})
            elif kind == "done":
                sources = ev["sources"]
        return {"text": text.strip(), "sources": sources, "trace": trace, "verified": verified}

    async def finish_turn():
        user_text, ai_text, sources, trace, verified = turn.user.strip(), turn.ai.strip(), [], [], None
        if turn.answer:   # a document question: keep the full, verified answer and its sources
            ai_text = turn.answer["text"] or ai_text
            sources, trace, verified = turn.answer["sources"], turn.answer["trace"], turn.answer["verified"]
        turn.user, turn.ai, turn.answer = "", "", None
        await out_json({"type": "turn_complete"})
        if not (user_text and ai_text):
            return
        try:
            state["conv_id"] = await convs.save_exchange(user_id, state["conv_id"], user_text, ai_text, sources, trace, verified)
        except Exception as e:  # the conversation still works; it just isn't saved
            print(f"[voice] could not save the exchange: {type(e).__name__}: {e}")
            return
        history.extend([{"role": "user", "text": user_text}, {"role": "ai", "text": ai_text}])
        del history[:-HISTORY_MESSAGES]
        await out_json({"type": "saved", "conversation_id": state["conv_id"]})

    async with client.aio.live.connect(model=GEMINI_LIVE_MODEL, config=live_config()) as session:

        async def tool_job(call):
            await out_json({"type": "status", "state": "searching"})
            if call.name == TOOL_NAME:
                question = str((call.args or {}).get("question") or turn.user).strip()
                try:
                    turn.answer = await ask_documents(question)
                    payload = {"result": turn.answer["text"] or "Nothing about this was found in the documents."}
                    if turn.answer["verified"] is False:
                        payload["note"] = "This answer could not be fully verified against the documents."
                except Exception as e:
                    print(f"[voice] document search failed: {type(e).__name__}: {e}")
                    payload = {"result": "The document search failed. Tell the user you can't search right now."}
            else:
                payload = {"result": f"Unknown tool {call.name}."}
            if behavior == types.Behavior.NON_BLOCKING:
                payload["scheduling"] = "INTERRUPT"
            try:
                await session.send_tool_response(function_responses=[
                    types.FunctionResponse(id=call.id, name=call.name, response=payload)])
            except Exception as e:  # e.g. the user interrupted and the call was cancelled meanwhile
                print(f"[voice] tool response not delivered: {type(e).__name__}: {e}")
            await out_json({"type": "status", "state": "answering"})

        async def handle(m: types.LiveServerMessage):
            sc = m.server_content
            if sc:
                if sc.model_turn:
                    for part in sc.model_turn.parts or []:
                        if part.inline_data and part.inline_data.data:
                            await out_bytes(part.inline_data.data)   # 24 kHz 16-bit PCM speech
                if sc.input_transcription and sc.input_transcription.text:
                    turn.user += sc.input_transcription.text
                    await out_json({"type": "transcript", "role": "user", "text": sc.input_transcription.text})
                if sc.output_transcription and sc.output_transcription.text:
                    turn.ai += sc.output_transcription.text
                    await out_json({"type": "transcript", "role": "ai", "text": sc.output_transcription.text})
                if sc.interrupted:   # the user spoke over the assistant: the browser must drop queued speech
                    await out_json({"type": "interrupted"})
                if sc.turn_complete:
                    await finish_turn()
            if m.tool_call:
                for call in m.tool_call.function_calls or []:
                    jobs[call.id] = asyncio.create_task(tool_job(call))
            if m.tool_call_cancellation:
                for call_id in m.tool_call_cancellation.ids or []:
                    if job := jobs.pop(call_id, None):
                        job.cancel()
            if m.go_away:
                await out_json({"type": "info", "message": "This voice session is about to end."})

        async def from_browser():
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    return
                data = msg.get("bytes")
                if data is not None:
                    if 0 < len(data) <= MAX_FRAME:
                        await session.send_realtime_input(audio=types.Blob(data=data, mime_type="audio/pcm;rate=16000"))
                    continue
                try:
                    event = json.loads(msg.get("text") or "")
                except ValueError:
                    continue
                kind = event.get("type") if isinstance(event, dict) else None
                if kind == "pause":
                    await session.send_realtime_input(audio_stream_end=True)   # mic muted: tell Gemini the stream paused
                elif kind == "stop":
                    return

        async def from_gemini():
            while True:   # receive() ends after every finished turn, so keep asking for the next one
                got_any = False
                async for m in session.receive():
                    got_any = True
                    await handle(m)
                if not got_any:   # nothing at all: Gemini closed the connection
                    await out_json({"type": "error", "message": "The voice connection was closed. Please start again."})
                    return

        async def deadline():
            await asyncio.sleep(MAX_SECONDS)
            await out_json({"type": "error", "message": "The voice session reached its time limit."})

        await out_json({"type": "ready"})
        runners = [asyncio.create_task(f()) for f in (from_browser, from_gemini, deadline)]
        try:
            done, _ = await asyncio.wait(runners, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                t.result()   # re-raise whatever ended the session (a clean return does nothing)
        finally:
            everything = [*runners, *jobs.values()]
            for t in everything:
                t.cancel()
            await asyncio.gather(*everything, return_exceptions=True)


async def serve(ws: WebSocket, authenticate: Callable[[str], Awaitable[str]], allowed_origin: str) -> None:
    """The /voice endpoint: checks the origin and the user, then runs the session."""
    origin = ws.headers.get("origin")
    if origin and origin.rstrip("/") != allowed_origin.rstrip("/"):
        await ws.close(code=1008)
        return
    await ws.accept()

    async def refuse(message: str):
        try:
            await ws.send_json({"type": "error", "message": message})
            await ws.close(code=1008)
        except Exception:
            pass

    try:   # the first message must be {"type":"start","token":...}: browsers can't set headers on a WebSocket
        hello = await asyncio.wait_for(ws.receive_json(), timeout=10)
        if not isinstance(hello, dict) or hello.get("type") != "start":
            raise ValueError("bad start message")
        user_id = await authenticate(str(hello.get("token") or ""))
    except Exception:
        return await refuse("Please sign in again.")

    conv_id, history = hello.get("conversation_id"), []
    if conv_id:
        try:
            history = await convs.load_history(user_id, str(uuid.UUID(str(conv_id))))
        except ValueError:
            history = None
        if history is None:
            return await refuse("That conversation was not found.")
        conv_id = str(uuid.UUID(str(conv_id)))

    try:
        await run_voice(ws, user_id, conv_id, history)
    except WebSocketDisconnect:
        pass
    except Exception as e:
        print(f"[voice] session error: {type(e).__name__}: {e}")
        await refuse(friendly_error(e))
    else:
        try:
            await ws.close()
        except Exception:
            pass