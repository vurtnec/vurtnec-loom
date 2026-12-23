"""Load optional channel implementations only for configured notifications."""
from importlib import import_module

CHANNELS = {
    "feishu": "FeishuNotifier", "email": "EmailNotifier", "wechat": "WeChatNotifier",
    "webhook": "WebhookNotifier", "dingtalk": "DingTalkNotifier", "teams_reply": "TeamsReplyNotifier",
}


async def send(config, notifications, context):
    sent = True
    for notif in notifications:
        try:
            name = CHANNELS[notif.type]
            module = import_module(f".notifiers.{notif.type}_notifier", __package__)
            notifier = getattr(module, name)(config)
            if not await notifier.send(notif.settings, context):
                sent = False
        except Exception as exc:
            sent = False
            print(f"  Notification error ({notif.type}): {type(exc).__name__}")
    return sent
