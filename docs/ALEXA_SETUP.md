# Alexa (Echo) → Raspberry Pi 5 → Aussie Sport Guide

Goal: "Alexa, turn on the TV" wakes the TV and lands on the Guide; "Alexa, play Fox Footy"
tunes a channel; "Alexa, goodnight TV" puts the TV in standby. Everything runs on your home
network — no Alexa skill to write, no port-forwarding.

```
Echo  ──cloud──▶  Home Assistant (on the Pi)  ──JSON-RPC (LAN)──▶  Kodi  ──▶  Aussie Sport Guide
                                                                     └──HDMI-CEC──▶  TV
```

## 1. What the add-on gives you

One plugin entry point that takes a plain sentence:

```
plugin://plugin.video.aussport.guide/?mode=voice&say=<sentence>
```

or, as a JSON-RPC call (a notification Pluto's background service picks up - `Addons.ExecuteAddon` would work too, but for a plugin Kodi opens its own Videos window first, so the viewer sees Kodi's skin before Pluto):

```json
{"jsonrpc": "2.0", "id": 1, "method": "JSONRPC.NotifyAll",
 "params": {"sender": "pluto", "message": "say", "data": {"say": "play fox footy"}}}
```

Sentences understood:

| Say | Does |
|---|---|
| `turn on the tv` / `tv on` / `wake up` | HDMI-CEC power-on + switch the TV to the Pi, open the add-on |
| `turn off the tv` / `tv off` / `goodnight` / `standby` | stop playback, HDMI-CEC standby (TV off, Pi stays on) |
| `stop` / `pause` / `mute` | stop playback |
| `open sport` / `open movies` / `open tv shows` / `open kids` / `go home` | open that section |
| `open the guide` | the TV Guide menu |
| `open favourites` / `show my channels` | the Guide on your starred channels |
| `play fox footy` / `watch channel 7` / `switch to abc news` | tune a channel by name (aliases like "Seven", "Nine", "ABC" work) |
| `search for happy gilmore` / `find bluey` | opens Search with the words typed in |

Anything that is not a channel name falls back to Search with the words pre-entered.

## 2. Pi 5 prerequisites

1. **Kodi** (LibreELEC or Raspberry Pi OS + Kodi) with the add-on installed.
2. **Kodi's web server**: Settings → Services → Control → *Allow remote control via HTTP* (port 8080,
   set a username/password) and *Allow remote control from applications on other systems*.
3. **HDMI-CEC**: Settings → System → Input → Peripherals → CEC Adapter: enable, tick
   *Switch source to this device on startup* and *Put devices in standby mode when deactivating screensaver*
   off (the add-on sends standby itself). Your TV must have CEC on (Samsung "Anynet+", LG "Simplink",
   Sony "Bravia Sync", Hisense "Anyview" etc.).
4. **Power**: leave the Pi on 24/7 (≈3 W idle). A Pi cannot be woken over the network from off, so
   "off" means TV standby with the Pi still listening. If you really want the Pi fully off, put it on an
   Argon remote power button *after* "goodnight TV" — it will take ~40 s to
   boot next time.

## 3. Home Assistant on the Pi

Home Assistant (HA) is a free smart-home hub. Easiest is the container next to Kodi
(Raspberry Pi OS 64-bit):

```sh
sudo apt install -y docker.io
sudo docker run -d --name homeassistant --restart=unless-stopped --network=host \
  -e TZ=Australia/Sydney -v /home/pi/ha:/config ghcr.io/home-assistant/home-assistant:stable
```

Open `http://<pi-ip>:8123`, create the account, then **Settings → Devices & services → Add
integration → Kodi**: host `127.0.0.1`, port `8080`, the web-server username/password.
HA now has a `media_player.kodi` entity.

(On LibreELEC, run HA on any other always-on box — a second Pi, a NAS — and point the Kodi
integration at the LibreELEC box's IP instead of 127.0.0.1.)

## 4. Scripts HA exposes to Alexa (ready-made package)

Everything is in **`docs/homeassistant/pluto_alexa.yaml`** in the source ZIP. Click by click:

1. HA → Settings → Add-ons → *File editor* (install it if missing) → open.
2. Click the folder icon, create a folder `packages` next to `configuration.yaml`, and inside it a new
   file `pluto_alexa.yaml`; paste the whole file in and save.
3. Open `configuration.yaml` and add (keep whatever is already there):

   ```yaml
   homeassistant:
     packages: !include_dir_named packages
   ```

4. Open `secrets.yaml` and add:

   ```yaml
   kodi_host: 192.168.1.50      # the Pi's IP (Settings → System info in Kodi); 127.0.0.1 if HA runs on the Pi
   kodi_user: kodi
   kodi_pass: your-web-server-password
   ```

5. Settings → System → Restart → *Restart Home Assistant*. Under Settings → Automations & scenes →
   *Scripts* you now have TV On/Off, TV Guide, My Channels, Pluto Sport/Movies/Shows/Kids/Apps,
   one per channel (Seven, Nine, Ten, ABC, ABC News, SBS, Fox Footy/Cricket/League/Sports, The Footy),
   Pluto Search and Footy Night. Press *Run* on one — the TV should react; if it does, the Kodi side is done.

Adding a channel: copy any `pluto_ch_*` block, change the key, `alias` (what Alexa will hear) and the
words after `play` (must match a channel name in the Guide — "Seven", "Nine", "ABC" style aliases work).

Search by voice: Alexa can't pass free words to a scene, so make a routine per phrase you use —
action 1 *Home Assistant → Pluto search words* set to e.g. `bluey`, action 2 *Pluto Search*. (With
the skill you can instead expose `input_text.pluto_search` and say "Alexa, set Pluto search words to bluey".)

## 5. Link Alexa

Two options:

* **Free** — your own Alexa Smart Home skill needs a public HTTPS URL for HA: a free Tailscale Funnel
  (Tailscale in Docker on the Pi, `docker exec tailscale tailscale funnel --bg 8123`; no router access or domain needed) plus free Amazon developer
  and AWS accounts; follow <https://www.home-assistant.io/integrations/alexa.smart_home/>.

In the Alexa app: *Devices → Discover*. Each script shows up as a scene called by its alias, so:

* "Alexa, turn on **TV On**" → TV wakes, Pi input, add-on on screen.
* "Alexa, turn on **Fox Footy**" → channel plays.
* "Alexa, turn on **TV Off**" → standby.

Then make **Routines** so the phrasing is natural (Alexa app → More → Routines → + → *When this
happens → Voice* → type the phrase → *Add action → Smart Home → Scenes* → pick the script):

| You say | Routine action |
|---|---|
| "Alexa, turn on the TV" | TV On |
| "Alexa, goodnight TV" | TV Off |
| "Alexa, stop the TV" | TV Stop |
| "Alexa, what's on" / "open the guide" | TV Guide |
| "Alexa, my channels" | My Channels |
| "Alexa, put the footy on" | Fox Footy (or The Footy) |
| "Alexa, put the cricket on" | Fox Cricket |
| "Alexa, put on channel seven" | Channel Seven |
| "Alexa, ABC news" | ABC News |
| "Alexa, movie time" | Pluto Movies |
| "Alexa, find me a show to watch" / "what should I watch" | Find Me A Show (plays the top *You might like* show straight away) |
| "Alexa, find me a movie to watch" | Find Me A Movie (plays the top pick) |
| "Alexa, kids TV" | Pluto Kids |
| "Alexa, footy night" | Footy Night (TV on, then Fox Footy) |

Original wording: Routine "when I say *turn on the TV*" →
action *Smart Home → TV On*; "*goodnight TV*" → *TV Off*; "*put the footy on*" → *Fox Footy*.

## 5b. Specific titles by voice (custom skill)

Scenes cannot carry free words, so "play Bluey" needs a second, free skill (same Lambda):

1. developer.amazon.com → Create Skill → name `Pluto Voice`, locale English (AU), **Custom**, *Start from Scratch*, *Provision your own* → Create.
2. In AWS, Lambda `pluto-alexa` → Add trigger → *Alexa Skills Kit* → paste this skill's ID (Endpoint page) → Add; the console
   refuses the ARN until this exists (the Lambda tells the two skills apart by the request shape).
3. Endpoint → AWS Lambda ARN → Default Region = the `pluto-alexa` ARN → Save.
4. Interaction Model → **JSON Editor** → paste `docs/alexa/pluto_custom_skill_model.json` → Save → **Build Model**.
   The invocation name is `pluto player` (Amazon requires two words).
5. Test tab → set to *Development*; Distribution → Public Name `Pluto Voice` (so it is not confused with the Smart Home
   skill, also called Pluto); the Alexa app lists it under Your Skills → Dev.

Then say "Alexa, **open Pluto Player**" (or a Routine phrase such as "TV time" whose action is *Skills → Pluto Voice*) and
Pluto keeps listening: "**I want to watch Bluey**", "**play The Bear**", "**find me a movie**" - no prefix,
one after another, until "stop". One-shot forms work too: "Alexa, ask Pluto Player to play Bluey". Pluto matches the title in its catalogue first, TMDB after; a show
starts at episode 1, a movie plays straight away, and when nothing matches Search opens with the words.
To skip even "open Pluto Player" when the TV comes on: the package exposes a **Pluto TV On** contact sensor (on
while Kodi is reachable). After *Discover devices*, Alexa app → Routines → + → When: *Smart Home* → Pluto TV On →
*Opens* → Action: *Skills* → Pluto Player. Alexa then asks "What would you like to watch?" as soon as the TV is
up; the first title needs no prefix. Alexa ends a skill after ~8 s of silence, so later requests start with
"Alexa, open Pluto Player" (or a Routine phrase such as "TV time").

Outside an open session Amazon requires the skill name ("ask Pluto Player"); a bare "play Bluey" goes to Fire TV.

## 5c. Any title without Alexa (Home Assistant Assist)

`docs/homeassistant/pluto_sentences.yaml` (copy to `<config>/custom_sentences/en/pluto.yaml`, restart HA) teaches
Home Assistant's own voice the same sentences, so the Alexa custom skill is optional:

- **Phone**: Home Assistant app → the Assist (microphone / chat) button → "I want to watch Bluey", "play The Bear",
  "put on Elemental", "find me a movie". Free text: a show released today works. Pluto opens its page.
- **Typed**: the dashboard card (`docs/homeassistant/pluto_remote_card.yaml`) has a *Show or movie* box and a
  **Watch** button (`script.pluto_watch_typed`).
- "Tell Pluto open the guide" passes any Pluto sentence through.

After changing the package: Settings → System → Restart. If Assist answers "Sorry, I couldn't understand that", the
sentence did not match - say it as "I want to watch <title>".

## 5d. Bare "Alexa, I want to watch Bluey" (Video skill)

Amazon routes "I want to watch / watch / play <title>" to *video skills* only. A home-built one works in development
on your own account (no certification), with the same `pluto-alexa` Lambda:

1. developer.amazon.com → Create Skill → name `Pluto TV`, English (US), type **Smart Home** → model **Video** → Provision
   your own → Create. Copy the Skill ID.
2. AWS → Lambda `pluto-alexa` → Code → paste `docs/alexa/lambda_function.py` → Deploy. Add trigger → *Alexa Smart Home*
   → this Skill ID.
3. Console → Video → Service Endpoint → Default = the Lambda ARN; Country: Australia (or United States); Save.
4. **Account linking** (required): developer.amazon.com → Login with Amazon → *Create a New Security Profile* (any name,
   privacy URL e.g. https://example.com) → Web Settings → Allowed Return URLs = the three *Alexa Redirect URLs* shown
   on the skill's Account Linking page. In the skill: Authorization URI `https://www.amazon.com/ap/oa`, Access Token URI
   `https://api.amazon.com/auth/o2/token`, Client ID / Secret from the security profile, Scope `profile`, grant type
   Auth Code → Save.
5. Alexa app → More → Skills & Games → Your Skills → Dev → Pluto TV → Enable → sign in with your Amazon account →
   Discover devices: a TV called **Pluto** appears. Alexa app → Devices → TV & Video → Pluto → link it to the Echo in
   the TV room when asked which device controls it.
6. Say "Alexa, **I want to watch Bluey**" / "watch The Bear" / "play Kath and Kim" - no skill name. The first time Alexa
   may ask "on which device?" - answer "Pluto".

The Lambda tells this skill from the Smart Home one by the account-linking token (Login with Amazon tokens start with
`Atza|`). Alexa resolves the title against IMDb and sends it as a Video entity; Pluto opens that show's or movie's page.

## 6. Quick test without Alexa

From any PC on the LAN:

```sh
curl -u kodi:PASS -H 'Content-Type: application/json' http://<pi-ip>:8080/jsonrpc -d \
 '{"jsonrpc":"2.0","id":1,"method":"JSONRPC.NotifyAll","params":{"sender":"pluto","message":"say","data":{"say":"open sport"}}}'
```

If the Sport section opens on the TV, everything downstream of Alexa works; the rest is the HA ↔ Alexa link.

## 7. Troubleshooting

* **TV does not turn on** — CEC off on the TV, or the HDMI cable/port does not carry CEC (try HDMI 1).
  Test in Kodi: Settings → System → Input → Peripherals → CEC Adapter → *Send inactive source*.
* **Channel not found, Search opens instead** — the spoken words did not match a channel name in your
  playlists; check the exact name in the Guide and add a routine with that wording.
* **HA can't reach Kodi** — Kodi web server off, wrong port, or *Allow remote control from applications on
  other systems* unticked.


## Linking without a subscription

Follow the website's **Alexa** phase (docs/site/index.html) or Part G of PI5_ARGON_SSD.md: Tailscale Funnel for HTTPS (no router changes), your own Smart Home skill, the AWS function in docs/alexa/lambda_function.py (which also holds the "say it before the Pi is on" mailbox). Nothing is paid monthly.
