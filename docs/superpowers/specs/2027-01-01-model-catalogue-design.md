# Model catalogue: chosen models per LLM server, one model list, models loaded on demand

Status: design, 2027-01-01. Owner decisions are marked **(decided)**; everything else is a proposal in this document.

## Why

Ask Data and the SQL copilot list every model a server reports: LM Studio alone offers 49, most of them never meant for SQL.
Only the ai_query server (Lemonade) has a hand-typed allow-list, and it is the only OpenAI-compatible server the studio can
know; a second one (an Unsloth server on the same AI machine) cannot be added. Picking a model also means picking a server,
and when the model is not loaded the request fails or waits minutes while the server loads it (Lemonade answered 409
"slots pinned" on 2027-01-01 because its one chat slot was taken).

The owner wants to choose, once, which models are offered, from every server; to pick only a model in Ask Data and the
copilot; and to have the studio find the server, load the model when needed and unload what stands in the way.

## Goals

1. **(decided)** Per server, the administrator ticks the models that are offered. Only ticked models appear in Ask Data, the
   SQL copilot and the notebook assistant, and only they can be named in `ai_query` and the text AI functions.
2. **(decided)** Any number of OpenAI-compatible servers (Lemonade, Unsloth, a plain OpenAI-compatible server), next to
   Ollama, LM Studio and the cloud providers.
3. **(decided)** A ticked model gets an alias `<PREFIX>_<model id>`, the prefix per server: `LM` (LM Studio), `LEM` (Lemonade),
   `UNS` (Unsloth), `OLL` (Ollama), `OAI` / `GEM` / `ANT` (cloud). The same model on two servers is two entries. The alias is
   the only name users see and type; it says which server answers.
4. **(decided)** Users pick a model (an alias) only; the studio knows its server.
5. **(decided)** Servers on the same machine share its GPU. Before loading a model, the studio unloads the chat models loaded
   on every server of that machine (Lemonade and Unsloth share the AI server; LM Studio runs on another machine).
6. **(decided)** When the model is not loaded and its machine is answering another call with another model, the user gets a
   warning instead of a wait or a cut-off: it names a free copy of a usable model if there is one, else it advises asking an
   administrator to make the model available on LM Studio.
7. Defaults from the comparison of 2027-01-01 (19 copilot questions on the VPS data, one run each): Qwen4-35B-A3B on Lemonade
   18 of 19 right, 13 s an answer; gemma-4-12b on LM Studio 15 of 19, 39 s; gemma-4-26b-a4b-qat on LM Studio did not answer
   within 300 s. So the studio's default model is `LEM_Qwen4-35B-...` and the suggested fallback `LM_google/gemma-4-12b`.

## Non-goals

- Choosing a copy automatically or balancing load between copies: the user picks; the warning only suggests.
- Tracking GPU memory; downloading, converting or deleting models on a server.
- Managing what happens on a server outside the studio's own calls (someone chatting in LM Studio's own window).
- Changing the LLM gateway's limits per role (`web/llm_gateway.py`): they apply unchanged.

## Anti-goals (a failure even if it works)

- The studio unloads a model while a call of its own is still answering on that machine.
- A server address, API key or an unticked model reaches the browser or a prompt.
- Existing SQL with `ai_query('<model>', ...)`, vector indexes built with an embedding model, or a saved default stops
  working because the model got an alias.

## Approaches

- **A. A catalogue in the studio (chosen).** The server list, ticks and aliases live in `llm_config.json`; one small adapter per
  server type lists, loads and unloads models. Fits the existing settings, the gateway and the address checks; no new service.
- **B. Each server's own visibility settings.** LM Studio and Lemonade have no "offer only these to this client" setting, and
  nothing would unload across servers. Rejected.
- **C. A proxy in front of every server (e.g. LiteLLM).** One more container to run and secure, it knows nothing of two servers
  sharing a GPU, and the studio would still need the ticks. Rejected.

## What the administrator sees

Platform Settings > AI > **LLM servers** replaces today's separate Ollama, LM Studio and "Local OpenAI-compatible server"
blocks (the cloud key fields stay where they are):

```
LLM servers                                                    [+ Add server]
┌ Lemonade          type Lemonade      machine ai-server    prefix LEM    ● connected
│ address  http://<ip>:8000/api/v1      key ••••••            [Refresh models]
│ ☑ Qwen4-35B-A3B-GGUF-modelscope-UD-Q6_K_XL   LEM_Qwen4-35B-...   chat       loaded
│ ☐ NemoChonk-Nano-95B-A7B-Preview-GGUF        LEM_NemoChonk-...   chat
│ ☑ nomic-embed-text-v2-moe-GGUF               LEM_nomic-embed...  embedding  loaded
└ ...
┌ LM Studio         type LM Studio     machine workstation  prefix LM     ● connected
│ ☑ google/gemma-4-12b                          LM_google/gemma-4-12b  chat   loaded
│ ☐ deepseek-r1-0528-qwen3-8b ... (47 more, collapsed: "show all 49")
└ ...
Default model  [LEM_Qwen4-35B-...  v]     Fallback suggested when busy  [LM_google/gemma-4-12b  v]
```

- A server: name, type (Lemonade, Unsloth, LM Studio, Ollama, OpenAI-compatible), address, API key (stored like today's keys,
  never shown), machine label (free text; servers with the same label share a GPU), prefix (default from the type, editable).
- Refresh lists the server's models now; the list is also refreshed when the settings open. A ticked model that the server
  no longer reports stays ticked and is shown as "not on the server".
- Kind per model: chat or embedding (from the server where it says so, else chat; the administrator can change it).
  Embedding models are offered to vector search; chat models everywhere else.
- Save refuses two ticked models with the same alias (naming both), an empty prefix, and a prefix that is not `[A-Z]{1,8}`.

## What users see

Ask Data, the SQL copilot and the notebook assistant have one model picker (no separate provider picker): the ticked chat
models the user's role may use, by alias, with the server's name in small text and a "loaded" mark. The default is the
studio's default model when the user may use it, else the first one.

When a request cannot start:

- *The AI server is busy answering with LEM_Qwen4-35B-...; LEM_NemoChonk-... would have to be loaded there first. Try again in
  a few minutes, or use LM_google/gemma-4-12b, which is free.* (the fallback first, then other free models the user may use)
- *The AI server is busy answering with LEM_Qwen4-35B-...; LEM_NemoChonk-... would have to be loaded there first. Try again in
  a few minutes, or ask an administrator to make this model available on LM Studio.* (no free alternative)
- *LEM_NemoChonk-... cannot be loaded: the server keeps <model> pinned. An administrator has to unload it on the server.*

While a model loads, the answer takes longer; the reply says so afterwards ("LEM_NemoChonk-... was loaded first: 82 s").

## Rules

- **Roles.** Chat models of OpenAI-compatible servers stay for administrators and power users only (`LLM_ROLES`, today's rule
  for the ai_query server); Ollama and LM Studio models for every role; then the gateway's providers per role apply
  (Lemonade / Unsloth / plain = provider `local`, LM Studio `lmstudio`, Ollama `ollama`, cloud as today).
- **Addresses.** Every OpenAI-compatible server's address passes `llm_settings.check_local_base_url` (a literal private,
  NetBird or loopback IP), checked again on every call, no proxy, no redirect, as today. Addresses and keys never leave the
  server side.
- **Resolving a name.** An alias resolves to (server, model id). For compatibility, the bare model id of a model that was in
  `ai_query_models` or `embedding_models` before the upgrade also resolves (to the server it is ticked on) as long as it is
  ticked on exactly one server; this keeps existing SQL, vector indexes and saved defaults working. New SQL should use aliases.
- **Loading (per machine, one lock).** A call for a model that is loaded goes straight through. For a model that is not
  loaded: if the studio has a call running on that machine (any server with the same machine label), refuse with the busy
  warning; otherwise, under the machine's lock, unload every loaded chat model on every server of that machine (never an
  embedding model, never a pinned model: a pinned one in the way is the pinned error), load the model, then send the call.
  Calls that arrive during a load for the same model wait for it; for another model they get the busy warning. A server's own
  "busy" flag (Lemonade's `is_busy`) counts as a running call. A load gets `LLM_LOAD_TIMEOUT` seconds (proposed 600).
- **Servers that cannot load or unload** (a plain OpenAI-compatible server; LM Studio and Ollama load on demand themselves):
  no unloading by the studio; the call is sent and the server loads the model. If Unsloth turns out to have no unload API,
  it is treated the same, and loading on Lemonade may then fail for lack of memory: that error is passed on in plain words.
- **Records.** A load is one log line (server name, model alias, seconds, who asked) and the LLM gateway records the call as
  today, with the alias as its model.
- **Cloud providers.** Their model lists get ticks and aliases too; no loading.
- **The gateway's models per feature** (`llm_limits.feature_models`) hold aliases; a bare id there resolves like any other
  name. An Ask Data chat that stored a provider and model from before keeps working when its model still resolves, else it
  uses the default model (my call).

## Adapters (to verify against the real servers while building)

- **Lemonade**: models `GET /api/v1/models` (all, with `show_all`), loaded `GET /api/v1/health` (`all_models_loaded`: name, type,
  pinned, busy), `POST /api/v1/load` / `POST /api/v1/unload` with the model name.
- **Unsloth Studio** ("Unsloth UI Backend"): needs its API key; `/v1/models` answers 401 without it. Its load / unload API is
  not known yet; the builder checks it first and reports if there is none.
- **LM Studio**: models and loaded state `GET /api/v0/models`; loads on demand (JIT); unload only if its REST API offers one.
- **Ollama**: models `GET /api/tags`, loaded `GET /api/ps`, unload = `POST /api/generate {"model": m, "keep_alive": 0}`.
- **OpenAI-compatible (plain)**: `GET /v1/models`; no load or unload.

## Upgrade

The current settings become servers: Ollama and LM Studio (their hosts, all models unticked except the default ones in use),
and the "Local OpenAI-compatible server" as an OpenAI-compatible server named "Local server" with its `ai_query_models` and
`embedding_models` ticked (the administrator then sets its type to Lemonade and its machine label). Nothing an existing user
relies on disappears: see "Resolving a name".

## Left to the builder

The storage layout in `llm_config.json`, the adapter interface, how the settings screen collapses long lists, the exact
log line, and the tests (fake servers per type, one recording load / unload calls, and the busy / pinned / compatibility cases).
