"""Messages to ntfy, Slack, Microsoft Teams and Matrix, and how to set up each service."""
import json
from urllib.parse import quote
import uuid

TYPES = {
    "notify.ntfy": ("ntfy", 1, 2, 8, "fas fa-bell"),
    "notify.slack": ("Slack", 1, 2, 8, "fas fa-hashtag"),
    "notify.teams": ("Teams", 1, 2, 8, "fas fa-users"),
    "notify.matrix": ("Matrix", 1, 2, 8, "fas fa-comments"),
}
PROVIDERS = {kind: entry[0] for kind, entry in TYPES.items()}
# The environment variable of each setting. An installation without saved settings uses these.
CONFIG = {
    "ntfy": {"server_url": "NOCTIFLUX_NTFY_URL", "topic": "NOCTIFLUX_NTFY_TOPIC", "access_token": "NOCTIFLUX_NTFY_TOKEN"},
    "Slack": {"webhook_url": "NOCTIFLUX_SLACK_WEBHOOK"},
    "Teams": {"webhook_url": "NOCTIFLUX_TEAMS_WEBHOOK"},
    "Matrix": {"server_url": "NOCTIFLUX_MATRIX_URL", "room_id": "NOCTIFLUX_MATRIX_ROOM", "access_token": "NOCTIFLUX_MATRIX_TOKEN"},
}
NEEDED = {"ntfy": ("NOCTIFLUX_NTFY_TOPIC",), "Slack": ("NOCTIFLUX_SLACK_WEBHOOK",), "Teams": ("NOCTIFLUX_TEAMS_WEBHOOK",),
          "Matrix": tuple(CONFIG["Matrix"].values())}
# Where to find the settings of each service. The settings dialog shows this.
HINTS = {
    "Apprise": "Enter the address of your Apprise API server and the path of its notify endpoint, for example notify/home.",
    "Discord": "In the channel's settings choose Integrations, Webhooks, New Webhook and copy its URL. It ends with /webhooks/ID/TOKEN: enter both parts here.",
    "Gotify": "In Gotify choose Apps, Create Application, and copy its token. Enter the address of your Gotify server beside it.",
    "Language model": "Works with every program and service that offers the OpenAI chat protocol, such as Ollama (http://ADDRESS:11434), LM Studio, llama.cpp, vLLM, OpenRouter or OpenAI. Enter its address, the name of the model as it is listed there, and a key if it wants one. The text of the files, or small pictures of them, is sent to that address: choose a program on your own network to keep them at home. Pictures need a model that can look at pictures.",
    "Matrix": "Create an account for Noctiflux and invite it to the room. The room ID is in the room's settings under Advanced and starts with an exclamation mark. The access token is in that account's settings under Help and About. Messages are not encrypted, so choose a room without encryption.",
    "ntfy": "Choose a topic name that nobody can guess, and subscribe to it in the ntfy app. Leave the server empty for ntfy.sh. A token is only needed for protected topics.",
    "Pushbullet": "On pushbullet.com open Settings, Account and choose Create Access Token.",
    "Pushover": "Your user key is on the first page of pushover.net. For the API token choose Create an Application there.",
    "Slack": "On api.slack.com/apps create an app, turn on Incoming Webhooks, add one to a channel and copy its URL.",
    "Teams": "In the channel's menu choose Workflows, then the template that posts to a channel when a webhook request is received, and copy the address it shows at the end.",
    "TheTVDB": "Create an API key on thetvdb.com under Dashboard, Account, API Keys. A key of the subscriber kind also needs the PIN from your account page.",
    "TMDB": "On themoviedb.org open Settings, API and copy the API Read Access Token, the long one.",
    "Trakt": "Create an API app on trakt.tv under Settings, Your API Apps, and copy its client ID. Since July 2026 Trakt lets only VIP members create one. The profile of the user must be public.",
    "Telegram": "Write to @BotFather, send /newbot and copy the token. Then write to your new bot, and enter the ID of your chat with it.",
}


TESTABLE = frozenset(HINTS) - {"Trakt", "TheTVDB", "TMDB", "Language model"}


def supports(kind, model):
    return (set(model) <= {"title", "message"} | ({"priority"} if kind == "notify.ntfy" else set())
            and all(model.get(name) is None or isinstance(model[name], str) for name in ("title", "message"))
            and type(model.get("priority", 3)) is int and 1 <= model.get("priority", 3) <= 5)


def slack_text(text):
    """https://api.slack.com/reference/surfaces/formatting#escaping. Nobody is called with @channel this way."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def request(provider, config, title, body, model):
    """The address, headers, content and method of a message, or None when a setting is missing."""
    settings = {name: (config.get(name) or "").strip() for name in CONFIG[provider]}
    title, headers = title.strip() or "Noctiflux", {"Content-Type": "application/json"}
    token = settings.get("access_token")
    if token:
        headers["Authorization"] = "Bearer " + token
    if provider == "ntfy":
        if not settings["topic"]:
            return None
        return (settings["server_url"] or "https://ntfy.sh").rstrip("/") + "/", headers, {"topic": settings["topic"], "title": title, "message": body, "priority": model.get("priority", 3)}, "POST"
    if provider == "Matrix":
        if not all(settings.values()):
            return None
        address = f"{settings['server_url'].rstrip('/')}/_matrix/client/v3/rooms/{quote(settings['room_id'], safe='')}/send/m.room.message/{uuid.uuid4().hex}"
        return address, headers, {"msgtype": "m.text", "body": f"{title}\n{body}"}, "PUT"
    if not settings["webhook_url"]:
        return None
    if provider == "Slack":
        return settings["webhook_url"], headers, {"text": f"*{slack_text(title)}*\n{slack_text(body)}"}, "POST"
    # A TextRun shows the text as it is. A TextBlock would read file names as Markdown.
    lines = [{"type": "RichTextBlock", "inlines": [{"type": "TextRun", "text": text, **style}]}
             for text, style in ((title, {"weight": "Bolder", "size": "Medium"}), *((line, {}) for line in body.splitlines() if line.strip()))]
    card = {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard", "version": "1.4", "msteams": {"width": "Full"}, "body": lines}
    return settings["webhook_url"], headers, {"type": "message", "attachments": [
        {"contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None, "content": card}]}, "POST"


def from_environment(provider, environment):
    return {name: environment.get(variable, "") for name, variable in CONFIG[provider].items()}


def encode(content):
    return json.dumps(content).encode()
