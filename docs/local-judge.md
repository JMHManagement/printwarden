# Using another or a local vision model as the judge

The watcher's judge (the model that looks at the printer's pictures) is a config choice. The
default is Anthropic's Claude. You can instead point the watcher at any server that speaks the
OpenAI chat API, including a vision model running on your own machine. The pause rules do not
change with the model: see `docs/watcher-guidelines.md`.

**Honest status:** only the Anthropic backend has been tested on real prints. The
OpenAI-compatible backend is tested against fake servers only. No local model has been installed
or tried. Treat anything else as an experiment until you have checked it (see "Before you trust
a model").

## The config values

In `config.toml`:

| Setting | Meaning |
| --- | --- |
| `judge` | `"anthropic"`, `"openai"` (any OpenAI-compatible server) or `"none"` (detector only). Empty means `anthropic` if `anthropic_api_key` is set, else `none`. |
| `judge_url` | For `openai`: the base URL of the server, such as `http://localhost:11434/v1`. |
| `judge_api_key` | For `openai`: the API key. May be empty for local servers. |
| `judge_model` | For `openai`: the model name (required). For `anthropic`, the existing `watch_model` still applies. |

## Examples

Ollama (you install Ollama and pull a vision model yourself):

```toml
judge = "openai"
judge_url = "http://localhost:11434/v1"
judge_model = "<a vision model you pulled>"
```

llama.cpp server (started with a vision-capable model and its projector file):

```toml
judge = "openai"
judge_url = "http://localhost:8080/v1"
judge_model = "<the name the server reports>"
```

A hosted OpenAI-compatible API:

```toml
judge = "openai"
judge_url = "https://<your provider's base URL>/v1"
judge_api_key = "<your key>"
judge_model = "<a vision model your provider offers>"
```

vLLM works the same way as the llama.cpp example, with its own port.

This project does not download or install any model or server. You set those up yourself and
only tell the watcher where to find them.

## What the model must do

- Accept images inside chat messages (a vision model, not a text-only one).
- Follow a JSON schema for its answer (the fields are listed in `docs/watcher-guidelines.md`).
- Cope with a long prompt and several pictures per look.

Small models may fail the structured answer: invalid JSON, missing fields or a wrong value. When
that happens the look counts as "no opinion". A look with no opinion never pauses by itself, and
the detector-only fallback applies (the detector alone can pause only when it stays at a strong
score for several samples in a row). If you see many looks with no opinion, the model is too
small or the server does not support structured answers.

## Before you trust a model

Judging pictures of failed prints is hard, and a model that sounds sure can be wrong. Before
relying on one:

1. Run it for a while and label its looks Right or Wrong on the dashboard's Watcher page. They
   go into the verdict database.
2. Compare its labelled results with the Anthropic backend's on the same kind of prints (see "How
   to judge a judge" in the guidelines, and `tools/eval_watcher.py`).
3. Pay most attention to false pauses (a good print paused) and to failures it called "ok".

## Privacy

Every look sends photos of your room, the printer's status and a description of the job to
whichever endpoint you configure. With a local server on your own machine they stay there. With a
hosted API they go to that provider and are subject to its terms. The watcher also keeps its own
copy of each look in the local verdict database.
