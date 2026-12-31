<h1 align="center">PineComm</h1>

<p align="center"><b>A walkie-talkie for your self-hosted AI assistant. Hold to talk, let go, get an answer.</b></p>

<p align="center">
  <a href="LICENSE"><img alt="MIT license" src="https://img.shields.io/badge/license-MIT-2ea44f"></a>
  <img alt="Python 3.12" src="https://img.shields.io/badge/python-3.12-3776AB">
</p>

<p align="center"><img src="docs/screenshot.png" alt="PineComm on a phone: a short conversation above the hold-to-talk pad" width="300"></p>

PineComm is a small web app made for iPhone. Your voice is transcribed on your own computer with Whisper and sent to
your assistant, and the answer streams back to the page. It was built for
[Hermes Agent](https://github.com/NousResearch/hermes-agent), and the assistant is called "Hermie" throughout.

- **Hold to talk**, or attach photos, videos and files. **Stop** ends an answer that takes too long.
- **Spoken answers:** double-tap a reply to hear it, or turn on auto-speak. Six voices to choose from.
- **Survives a locked phone:** answers finish on the server and appear when you come back.
- **Works with Siri:** a step-by-step Shortcut guide is built in at `/guide`.
- **Quick or deep memory:** stay in the current chat, or also search long-term memory.
- **A backup when your assistant is down:** switch to an [Ollama](https://ollama.com) model on the same computer, and pick which one. Chat only.
- **Small:** one Python file, one HTML file, two Python packages.
- **One command to install**, and a `doctor` that says what's wrong.

## What you need

- A Linux computer that stays on, with Python 3.10 or newer (3.12 is what it's run on). The installer offers to add
  anything else that's missing.
- [Tailscale](https://tailscale.com/download), logged in on the computer and the phone. iPhones only allow the
  microphone over HTTPS, which Tailscale provides.
- An assistant with an OpenAI-compatible streaming API (`/v1/chat/completions`), already running. Hermes is the only
  one tested.

## Install

```bash
git clone https://github.com/KGthePM/PineComm.git && cd PineComm && ./install.sh
```

It checks your computer before changing anything. Then it:

1. asks for your assistant's address, model and key, what the assistant should call you, and a PIN for the page. Enter
   keeps the default, and it finds a Hermes key by itself
2. tests that your assistant answers
3. downloads the speech model (about 145 MB, once)
4. sets PineComm up to run in the background, from the folder you cloned
5. shares it with your own Tailscale devices, and prints the link

Run it again any time to check or repair the setup. It keeps your settings, token, prompt and messages.
`./install.sh --help` lists the options, including `--yes` for no questions.

### Add it to your iPhone

Open the link it printed (`https://<your-computer>.<your-tailnet>.ts.net:8447`) in Safari, then tap
**Share → Add to Home Screen**. For Siri, open the same link with `/guide` at the end.

## Something wrong?

```bash
.venv/bin/python server.py doctor
```

It checks everything from Python to the phone link and says how to fix what's broken.

## Update or uninstall

When a new version is out, the page shows **Update available**. Tap it to see what's new and update from your phone.
If the new version doesn't start, PineComm goes back to the one you had. The refresh button (↻) checks right away.

From the computer:

```bash
./install.sh --update       # get the newest version and restart
./install.sh --uninstall    # remove the background service and the Tailscale share
```

Uninstalling keeps your files, and lists the command to delete each one.

## Settings

- **`config.env`**: API address, model, key, your name, port and speech model. See
  [`config.env.example`](config.env.example), or run `./install.sh --reconfigure`.
- **`prompt.txt`**: create this to replace the default assistant instructions.

Both are ignored by git. After editing either one, run `systemctl --user restart pinecomm`.

Deep memory needs a [Hindsight](https://github.com/hindsightai/hindsight) server. Without one, the search is
skipped and you still get the recap of recent turns.

## Install by hand

<details>
<summary>The same steps without the installer</summary>

On Ubuntu or Debian, first: `sudo apt install python3-venv ffmpeg`

```bash
git clone https://github.com/KGthePM/PineComm.git && cd PineComm
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
install -m 600 config.env.example config.env    # then set your API address, model and key
.venv/bin/python server.py
```

In another terminal, share it with your own Tailscale devices:

```bash
tailscale serve --bg --https=8447 http://127.0.0.1:8790
```

To keep it running in the background, stop it (Ctrl-C) and run this from your PineComm folder:

```bash
mkdir -p ~/.config/systemd/user
sed "s|%h/PineComm|$PWD|" pinecomm.service.example > ~/.config/systemd/user/pinecomm.service
systemctl --user enable --now pinecomm
loginctl enable-linger    # keep running after you log out
```

</details>

## Security and privacy

> [!WARNING]
> **Keep PineComm on a private network. Never use Tailscale Funnel or open a port for it.**

- **Without a PIN, anyone who can open the page can use your assistant.** The page contains its own access token, so the
  token does not keep out other people on your tailnet. They can also press the update button, which only ever installs
  the newest version from the place you cloned.
- **To add, change or remove the PIN**, open Settings on the page. Each device asks for it once, then stays unlocked for a
  year after its last use. The Siri Shortcut isn't affected. Forgot it? On the computer, run
  `.venv/bin/python server.py set-pin`, which also makes every device ask once more.
- Devices that opened the page before you set the PIN may still have the token. `server.py new-token` replaces it, and
  prints what to do next. If you share your tailnet, also restrict the port with Tailscale access rules.
- Uploaded files are served without a token to anyone who has the link.
- Transcription is local. **Spoken answers are not:** their text goes to Microsoft's online voices through `edge-tts`.
- Your messages also go wherever your assistant's model runs.
- The last 200 turns are stored unencrypted in `replies.json`. Uploads over 30 days old are deleted when PineComm starts.

## How it works

```
phone ──HTTPS (Tailscale)──▶ server.py ──▶ Whisper (local) ──▶ your assistant
  ▲                                                                  │
  └──────────────────────── streamed answer ◀────────────────────────┘
```

Endpoints, design notes and iOS quirks are in [CLAUDE.md](CLAUDE.md).

## License

[MIT](LICENSE). The page embeds the Saira Semi Condensed font under the [SIL Open Font License](licenses/Saira-OFL.txt).
