"""Local preferences and one private JSON record per rental."""
from datetime import datetime, timezone
import json
import threading
import gaming as g

ZONES = {
    "Berlin": "W. Europe Standard Time", "London": "GMT Standard Time",
    "Paris": "Romance Standard Time", "Warsaw": "Central European Standard Time",
    "Helsinki": "FLE Standard Time", "UTC": "UTC", "New York": "Eastern Standard Time",
    "Chicago": "Central Standard Time", "Denver": "Mountain Standard Time",
    "Los Angeles": "Pacific Standard Time", "Tokyo": "Tokyo Standard Time",
    "Singapore": "Singapore Standard Time", "Sydney": "AUS Eastern Standard Time",
}
KEYS = {"German (Germany)": "0407:00000407", "German (Switzerland)": "0807:00000807",
        "English (US)": "0409:00000409", "English (UK)": "0809:00000809",
        "French (France)": "040c:0000040c", "Spanish (Spain)": "0c0a:0000040a",
        "Italian": "0410:00000410", "Polish": "0415:00000415", "Swedish": "041d:0000041d"}
guard = threading.RLock()


def apply(client=g):
    zone = ZONES[client.cfg["timezone"]]
    tip = KEYS[client.cfg["keyboard"]]
    # Keep the Windows UI language and existing keyboard alternatives.
    return client.guest(r"""
Set-TimeZone -Id '%s'
$tip = '%s'
$lang = Get-WinUserLanguageList
if (!$lang) { $lang = New-WinUserLanguageList 'en-US' }
if ($lang[0].InputMethodTips -notcontains $tip) {
    $lang[0].InputMethodTips.Add($tip)
    Set-WinUserLanguageList $lang -Force
}
Set-WinDefaultInputMethodOverride -InputTip $tip
(Get-TimeZone).Id
(Get-WinDefaultInputMethodOverride).InputMethodTip

""" % (zone, tip), timeout=240)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def records():
    with guard:
        entries = [json.loads(p.read_text(encoding="utf8")) for p in
                   (g.PRIVATE / "history").glob("[0-9]*.json")]
        return sorted(entries, key=lambda x: x["started"], reverse=True)


def update(instance, **values):
    with guard:
        folder = g.PRIVATE / "history"
        folder.mkdir(exist_ok=True, mode=0o700)
        path = folder / f"{int(instance)}.json"
        old = json.loads(path.read_text(encoding="utf8")) if path.exists() else {}
        if not old and "started" not in values:
            raise ValueError("Unknown deployment")
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(old | values, instance=int(instance)), indent=2), encoding="utf8")
        tmp.replace(path)


def matches(offer, history):
    return [h["instance"] for h in history if any(
        offer.get(key) is not None and str(offer[key]) == str(h["hardware"].get(key))
        for key in ("machine_id", "host_id"))]
