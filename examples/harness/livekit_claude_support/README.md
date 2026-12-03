# LiveKit support agent on Claude

A customer support voice agent built on LiveKit Agents, written as LiveKit's documentation
writes one. An `AgentServer` worker runs an `AgentSession` for each call:
- it hears the caller with Deepgram's speech-to-text;
- it answers with Anthropic's Claude;
- it speaks with Cartesia's text-to-speech.

The `SupportAgent` has three `@function_tool` methods over a small set of orders:
`look_up_order`, `start_return` and `return_policy`. They are the same agent and tools as
the OpenAI-compatible `livekit_support` example; only the session's speech and chat models
differ.

## How the kit runs it

The kit starts the worker with `python -m agent start`. The worker registers with the LiveKit
server under the name in `LIVEKIT_AGENT_NAME`, which livekit-agents reads itself, and joins a
room when it is dispatched there. Each call is a job with its own `SupportAgent`, so each call
has its own copy of the orders.

Tool calls are recorded from the session's own `function_tools_executed` events, so the
methods are traced as they are written. The kit binds its test world to the methods
themselves (`SupportAgent.look_up_order` and so on).

Each part of a call goes to its own provider:
- Deepgram's streaming speech-to-text, model `nova-3`, with Silero's voice activity detection
  cutting the caller's turns;
- Anthropic's Messages API, with the chat model in `ANTHROPIC_MODEL`;
- Cartesia's streaming text-to-speech, model `sonic-3`, with the plugin's default voice.

Silero's model is loaded once per worker process, in `prewarm`, and each call reads it from
`ctx.proc.userdata`.

## Environment

- `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`: the LiveKit server, read by
  livekit-agents itself.
- `DEEPGRAM_API_KEY`, `ANTHROPIC_API_KEY`, `CARTESIA_API_KEY`: one key per provider, each
  read by its own plugin when a call builds it. A call with one of them missing fails as it
  starts, with the plugin's error naming the missing variable. The module itself imports
  with none of them set.
- `ANTHROPIC_MODEL`: the chat model, default `claude-haiku-5-5`.
- `ANTHROPIC_BASE_URL` (optional): where the Anthropic client sends the chat requests. Unset,
  it sends them to `https://api.anthropic.com`, the API the key belongs to, so the module
  doesn't require it. Set it to route the chat model through a gateway that serves
  Anthropic's Messages API.

The speech models are written in the code, so a plugin release can't change the models a
call needs. Deepgram and Cartesia are reached on their own APIs with their own keys; they
don't go through a model gateway.

Install with `pip install -r requirements.txt` on Python 3.12.

The Anthropic SDK is pinned to `>=0.41,<1`, the range livekit-plugins-anthropic 1.8.3 itself
asks for. The plugin hands the SDK an `httpx.AsyncClient`, and the SDK from 1.0 on is built on
a different HTTP library, so a newer SDK would fail every call as it starts. The pin makes
that limit visible here, not only inside the plugin's metadata.

## Known limits

- A call end to end needs all three providers' keys. Reading the agent doesn't need any of
  them.
