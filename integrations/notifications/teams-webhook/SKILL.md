---
name: notifications-teams-webhook
description: Post a feed or operator notification to Microsoft Teams through a Power Automate Workflows webhook. Use whenever a step posts to a notifications channel.
---

# Notifications on a Microsoft Teams webhook

Post one message. Write it to a file first, so no shell quoting touches text that came from an
item:

```
{{host.python}} {{host.bundle}}/skills/notifications-teams-webhook/client.py <channel> <message file>
```

The channel is `feed` or `operator`. Read `references/capabilities.md` before posting: it holds what
a message carries, when a feed message is warranted, and how to dedupe one on the item.

## Mechanism

The client POSTs to the URL of a Workflows (Power Automate) flow that starts with the trigger
**When a Teams webhook request is received**. The body is the Adaptive Card message shape that
trigger accepts:

```
{"type": "message", "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive",
  "contentUrl": null, "content": {"type": "AdaptiveCard", "version": "1.2", "body": [...]}}]}
```

Office 365 connector ("Incoming Webhook") URLs are deprecated and being retired by Microsoft. The
same payload shape works on both, so a connector URL keeps working until it is retired, but set up
a Workflows webhook for anything new. The flow must contain an action that posts the card to a chat
or channel (for example "Post card in a chat or channel"), and its trigger's access setting must
let the factory's caller reach it.

## Configuration

- `webhookEnv` names the environment variable that holds the webhook URL. The URL is a credential:
  it lives only in that variable, never in the config, a prompt, a comment, a log or a published
  file, and the client never prints it. The URL must be `https` (plain `http` is accepted only for
  a loopback host, for local tests).
- The message becomes one Adaptive Card `TextBlock` per line. With Markdown, `**bold**`, `- `
  bullets and `[text](url)` links are rendered by Teams itself. Without it the text is sent as
  given, and Teams may still interpret Markdown characters in it.

## Behaviour

- The client always exits 0 and prints `<channel>: OK`, `SKIPPED (...)` or `FAILED (...)`. `OK`
  means the flow accepted the request (Workflows replies 202), not that the card reached Teams: a
  failing later action shows only in the flow's run history.
- HTTP 429 and 502/503/504 are retried up to 3 times with bounded backoff (the `Retry-After` header
  when given, capped at 30 s). Other HTTP errors fail at once.
- A post is limited to about 28 KB. A longer message is cut, ending in `…`, rather than rejected.
