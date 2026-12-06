"""Voice conversation entries in Home Assistant Activity."""

from homeassistant.core import callback

EVENT_VOICE_ACTIVITY = "rose_assistant_voice_activity"

_MESSAGES = {
    "conversation_started": "Voice conversation started",
    "user_speech_started": "User started speaking",
    "model_speech_started": "Model started speaking",
    "conversation_ended": "Voice conversation ended",
}


@callback
def async_describe_events(hass, async_describe_event):
    from . import DOMAIN

    @callback
    def describe(event):
        data = event.data
        return {
            "name": data["name"],
            "message": f"{_MESSAGES[data['event']]} · {data['conversation_id']}",
        }

    async_describe_event(DOMAIN, EVENT_VOICE_ACTIVITY, describe)
