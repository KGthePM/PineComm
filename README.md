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

- **Hold to talk**, or attach photos, videos and files.
- **Spoken answers:** double-tap a reply to hear it, or turn on auto-speak.
- **Survives a locked phone:** answers finish on the server and appear when you come back.
- **Works with Siri:** a step-by-step Shortcut guide is built in at `/guide`.
- **Quick or deep memory:** stay in the current chat, or also search long-term memory.
- **Small:** one Python file, one HTML file, two Python packages.

## What you need

- Linux with Python 3.12 (the version it's run on) and `ffmpeg`. On Ubuntu or Debian: `sudo apt install python3-venv ffmpeg`
- [Tailscale](https://tailscale.com) on the computer and the phone. iPhones only allow the microphone over HTTPS, which Tailscale provides.
- An assistant with an OpenAI-compatible streaming API (`/v1/chat/completions`). Hermes is the only one tested.

## Install

```bash
git clone https://github.com/KGthePM/PineComm.git && cd PineComm && ./install.sh
```

It checks your computer first, asks a few questions, and ends with the link to open on your phone.

### By hand

```bash
git clone https://github.com/KGthePM/PineComm.git ~/PineComm && cd ~/PineComm
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp config.env.example config.env    # then set your API address, model and key
.venv/bin/python server.py
```

In another terminal, share it with your own Tailscale devices:

```bash
tailscale serve --bg --https=8447 http://127.0.0.1:8790
```

Open `https://<your-computer>.<your-tailnet>.ts.net:8447` on your phone and use **Share → Add to Home Screen**.
The first voice message is slow because the Whisper model downloads then.

To keep it running in the background:

```bash
mkdir -p ~/.config/systemd/user
cp pinecomm.service.example ~/.config/systemd/user/pinecomm.service
systemctl --user enable --now pinecomm
loginctl enable-linger    # keep running after you log out
```

Something wrong? Run `.venv/bin/python server.py doctor`.

## Settings

- **`config.env`**: API address, model, key, your name and port. See [`config.env.example`](config.env.example).
- **`prompt.txt`**: create this to replace the default assistant instructions.

Restart PineComm after changing either one. Both are ignored by git.

Deep memory needs a [Hindsight](https://github.com/hindsightai/hindsight) server. Without one, the search is
skipped and you still get the recap of recent turns.

## Security and privacy

> [!WARNING]
> **Keep PineComm on a private network. Never use Tailscale Funnel or open a port for it.**

- **Anyone who can open the page can use your assistant.** The page contains its own access token, so the token does
  not keep out other people on your tailnet. If you share your tailnet, restrict the port with Tailscale access rules.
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
