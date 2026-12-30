# xcomfort-bridge-hass

<div align="center">

[![MegaLinter](https://img.shields.io/github/actions/workflow/status/javydekoning/ha-xcomfort-bridge/.github/workflows/mega-linter.yml?branch=main&style=flat&logo=GitHub&logoColor=white&label=Linter)](https://github.com/javydekoning/ha-xcomfort-bridge/actions/workflows/mega-linter.yml?query=branch%3Amain)
[![RuffLinter](https://img.shields.io/github/actions/workflow/status/javydekoning/ha-xcomfort-bridge/.github/workflows/ruff-linter.yml?branch=main&style=flat&logo=GitHub&logoColor=white&label=Ruff)](https://github.com/javydekoning/ha-xcomfort-bridge/actions/workflows/ruff-linter.yml?query=branch%3Amain)
[![Hassfest](https://img.shields.io/github/actions/workflow/status/javydekoning/ha-xcomfort-bridge/.github/workflows/hassfest.yml?branch=main&style=flat&logo=GitHub&logoColor=white&label=Hassfest)](https://github.com/javydekoning/ha-xcomfort-bridge/actions/workflows/hassfest.yml?query=branch%3Amain)

</div>

Eaton xComfort integration with Home Assistant. Note that you need the **xComfort Bridge** for this to work.

## Device Compatibility

✅ for "Yes, "❌ for "No" or ⚠️ for "Partial" functionality.

| Device                          | Device Type                                                                 | Tested | Functional |
|---------------------------------|-----------------------------------------------------------------------------|--------|------------|
| Push Button 1-Fold              | CTAA-01/04                                                                  | YES    | YES        |
| Push Button 2-Fold              | CTAA-02/04                                                                  | YES    | YES        |
| Push Button 4-Fold              | CTAA-04/04                                                                  | YES    | YES        |
| Push Button MultiSensor 1-Fold  | CTSA-01/04                                                                  | YES    | YES        |
| Push Button MultiSensor 2-Fold  | CTSA-02/04                                                                  | YES    | YES        |
| Push Button MultiSensor 4-Fold  | CTSA-04/04                                                                  | YES    | YES        |
| Remote Control 2-Channel (mini) | CHSZ-02/02                                                                  | YES    | YES        |
| Switching Plug                  | CSAP-01/F5-12E                                                              | YES    | No         |
| Heating Actuator                | CHAU-01/01-10E                                                              | YES    | YES        |
| Heating Valve                   | CHVZ-01/05                                                                  | YES    | YES        |
| Motion Sensor                   | CBMD-02/0X                                                                  | YES    | YES        |
| Water Sensor                    | [CWGA-0D/01](https://github.com/javydekoning/ha-xcomfort-bridge/pull/168)   | YES    | YES        |
| Binary Input Battery            | [CBEU-02/02](https://github.com/javydekoning/ha-xcomfort-bridge/pull/169)   | YES    | YES        |
| Temperature Input (battery)     | [CTEU-02/01](https://github.com/javydekoning/ha-xcomfort-bridge/issues/170) | YES    | YES        |
| Weather Station                 | [CWSA-04/01](https://github.com/javydekoning/ha-xcomfort-bridge/issues/112) | NO     | YES        |

**CSAP-01/F5-12E** is not reporting power consumption frequently enough to be reliable. Recommend to use Shelly or similar instead.

## Installation

From HACS

1. Add repository `javydekoning/ha-xcomfort-bridge`
2. Set type to _Integration_
3. Download the newly added integration.
4. Restart Home Assistant
5. Go to _Settings -> Devices & Services -> Add integration -> Eaton xComfort Bridge_

## Connection monitoring

A network outage (for example a switch rebooting during nightly updates) can kill the link to the bridge without either side noticing. The integration checks the link itself:

- When the bridge has sent nothing for the keep-alive interval, Home Assistant sends it a heartbeat. If the bridge doesn't answer within a few seconds, the connection is dropped and set up again.
- Every command waits for the bridge to confirm it. If no confirmation arrives, the integration reconnects and sends the command again. If the bridge stays unreachable for 30 seconds, the action fails with an error, and the entity keeps its last known state.
- While the bridge is unreachable, the integration keeps retrying, at most 30 seconds apart.

The keep-alive interval defaults to 30 seconds (the Eaton app uses 74). To change it, go to _Settings -> Devices & Services -> Eaton xComfort Bridge -> Configure -> Connection_.

Connection problems are logged as warnings, so they show up with the default log settings:

```text
Lost connection to xComfort bridge at 192.168.1.20: no answer to heartbeat, nothing received for 36 s. Reconnecting
Could not connect to xComfort bridge at 192.168.1.20: Cannot connect to host 192.168.1.20:80 [...]. Retrying, at most 30 s apart, until it is back
Reconnected to xComfort bridge at 192.168.1.20 after 4 min 12 s
```

## Credits

This repo is a (detached) fork of [jankrib/ha-xcomfort-bridge](https://github.com/jankrib/ha-xcomfort-bridge).

## Contributing & development

1. Create a parent dir (e.g. `~/xcomfort`)
2. Clone (your fork) of this repo. (e.g. `git clone git@github.com:javydekoning/ha-xcomfort-bridge.git -b dev`)
3. Open your IDE. Re-open in the `devcontainer`.
4. Run task "Run home assistant". Press `ctrl+shift+p` to open command pallet, `Tasks: Run task`, `Run Home Assistant`.
5. Optional, enable debug logging in `/workspaces/ha-xcomfort-bridge/config/configuration.yaml`:

```yaml
logger:
  default: warning
  logs:
    custom_components.xcomfort_bridge: debug
    xcomfort: debug
```

6. Run the linter before opening PR!

```bash
# Ruff
uvx ruff check --config .github/linters/.ruff.toml --fix
# Megalinter
npx mega-linter-runner --fix
```

## Using events in automations

This integration triggers events on button presses for push buttons, virtual Rc Touch buttons or remotes. There are 2 types:

- `press_up`
- `press_down`

The benefit of this is that you can map more devices than you could when you'd use them as "on/off". E.g. the below automation toggles a light, evertime a use presses up.

```yaml
alias: Toggle lamp with Remote
description: "Toggle living room lamp when remote button 1 (left) is pressed up."
triggers:
  - entity_id: event.remote_control_2_fold_button_1
    trigger: state
conditions:
  - condition: template
    value_template: "{{ trigger.to_state.attributes.event_type == 'press_up' }}"
actions:
  - target:
      entity_id: light.my_light
    action: light.toggle
mode: single
```
