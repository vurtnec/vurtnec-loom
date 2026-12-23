"""Named recipients only. A missing binding can never fall back to a group."""
import asyncio
import json
import re


def _send_direct(config, recipient, text, event_id):
    import lark_oapi as lark
    from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

    client = (lark.Client.builder().app_id(config["app_id"])
              .app_secret(config["app_secret"]).timeout(20).build())
    body = (CreateMessageRequestBody.builder().receive_id(recipient)
            .msg_type("text").content(json.dumps({"text": text}, ensure_ascii=False))
            .uuid(event_id).build())
    request = CreateMessageRequest.builder().receive_id_type("open_id").request_body(body).build()
    return client.im.v1.message.create(request).success()


async def deliver(config, reminder, name, text, event_id):
    channel = reminder.type
    settings = config.get(channel, {})
    recipient = settings.get("targets", {}).get(reminder.settings["target"])
    if not isinstance(recipient, str) or not recipient.strip() or "{{" in recipient:
        raise ValueError("Unbound personal reminder target")
    if channel == "feishu":
        if not re.fullmatch(r"ou_[a-zA-Z0-9_-]+", recipient):
            raise ValueError("Feishu personal target must be an open_id")
        if any(not settings.get(k) or "{{" in settings[k] for k in ("app_id", "app_secret")):
            raise ValueError("Missing Feishu application credentials")
        return await asyncio.to_thread(_send_direct, settings, recipient, f"{name}\n{text}", event_id)
    if channel == "email" and re.fullmatch(r"[^\s,;<>@]+@[^\s,;<>@]+", recipient):
        from .email_notifier import EmailNotifier
        return await EmailNotifier(config).send(
            {"to": recipient, "subject": name, "body_template": text}, {}
        )
    raise ValueError("Invalid personal notification channel or target")
